"""Reproduce the pinned AA metadata import and expand one verified shard at a time."""

import argparse
import fcntl
import hashlib
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import manifests
import native_aa
import qbit_backend
from bencode_torrent import parse_torrent_file

BASE = Path(__file__).resolve().parent
DATA = BASE / "aa-index"
EXPORT = "aa_derived_mirror_metadata_20260208"
BTIH = "2eafbb69cd213f597171e73d58fa5b6d162c8248"
META = DATA / (EXPORT + ".torrent")
PIN = {
    "torrents.json": (
        "https://web.archive.org/web/20261210013814id_/https://annas-archive.gl/dyn/torrents.json",
        "19fd1013dbf37f0031f0a0ddde7e0f87ec1dc7a06939e0e2dbfcd794cb3d19dc",
    ),
    META.name: (
        "https://web.archive.org/web/20261210000000id_/https://annas-archive.gl/dyn/small_file/torrents/other_aa/aa_derived_mirror_metadata/"
        + META.name,
        "85be7c3a4c6e621c188a982c6f95b6cd5ad7d7da053feba07eee46afdfa7dcc0",
    ),
}
GIB = 1024**3


def bootstrap():
    DATA.mkdir(exist_ok=True)
    for name, (url, digest) in PIN.items():
        dest = DATA / name
        with tempfile.TemporaryDirectory(dir=DATA) as temp:
            src = dest
            if not src.exists():
                src = Path(temp) / name
                subprocess.run(
                    [
                        "curl",
                        "-q",
                        "-fsSL",
                        "--compressed",
                        "--retry",
                        "2",
                        "--max-time",
                        "240",
                        "--max-filesize",
                        "32000000",
                        "--proto",
                        "=https",
                        "-o",
                        str(src),
                        url,
                    ],
                    check=True,
                )
            if hashlib.sha256(src.read_bytes()).hexdigest() != digest:
                raise ValueError("Wrong SHA-256 for " + name)
            if src != dest:
                os.link(src, dest)
    listing = manifests.verify(META, BTIH)
    return {
        int(i): (p.decode(), int(n.replace(b",", b"")))
        for i, p, n in re.findall(
            rb"^ *([0-9]+)\|\./([^\r\n]+)\r?\n *\|[^\r\n]*\(([0-9,]+)\)", listing, re.M
        )
    }


def transfer(folder, ids, listing, headroom):
    for delay in (0, 30, 90, 180):
        if delay:
            print(f"Retrying after {delay} seconds", flush=True)
            time.sleep(delay)
        try:
            return _transfer(folder, ids, listing, headroom)
        except subprocess.CalledProcessError:
            if delay == 180:
                raise


def _transfer(folder, ids, listing, headroom):
    folder.mkdir(parents=True, exist_ok=True)
    control = folder / (EXPORT + ".aria2")
    paths = [folder / listing[i][0] for i in ids]
    if not control.exists() and all(
        p.is_file() and p.stat().st_size == listing[i][1] for i, p in zip(ids, paths)
    ):
        return paths
    need = sum(listing[i][1] for i in ids)
    if shutil.disk_usage(folder).free < need + headroom:
        raise OSError(
            f"Paused before {ids}. Need {(need + headroom) / GIB:.1f} GiB free including import headroom."
        )
    if qbit_backend.backend_mode() == "qbit":
        manifest = parse_torrent_file(META, expected_btih=BTIH)
        client = qbit_backend.get_client()
        for i, p in zip(ids, paths):
            if p.is_file() and p.stat().st_size == listing[i][1]:
                continue
            p.parent.mkdir(parents=True, exist_ok=True)
            entry = manifest.file_by_index(i)
            tmp = p.with_name(p.name + ".part")
            client.fetch_byte_range(
                META,
                BTIH,
                entry.offset,
                entry.length,
                tmp,
                timeout=7200,
                keep_seeding=False,
            )
            if tmp.stat().st_size != listing[i][1]:
                raise ValueError("Unexpected size: " + p.name)
            tmp.replace(p)
        return paths
    subprocess.run(
        [
            "aria2c",
            "--no-conf",
            "--continue=true",
            "--auto-file-renaming=false",
            "--file-allocation=none",
            "--max-upload-limit=256K",
            "--seed-time=0",
            "--allow-overwrite=false",
            "--bt-stop-timeout=240",
            "--summary-interval=60",
            "--console-log-level=warn",
            "--dir=" + str(folder),
            "--select-file=" + ",".join(map(str, ids)),
            str(META),
        ],
        check=True,
    )
    for i, p in zip(ids, paths):
        if p.stat().st_size != listing[i][1]:
            raise ValueError("Unexpected size: " + p.name)
    return paths


def imported():
    done = {}
    for path in native_aa.databases():
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            done.update(db.execute("select name,records from shards"))
    return done


def sync(mode, limit):
    if mode in ("bootstrap", "status"):
        return process(mode, limit, None)
    DATA.mkdir(exist_ok=True)
    with (DATA / "sync.lock").open("a+") as lock, ThreadPoolExecutor(1) as worker:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return process(mode, limit, worker)


def process(mode, limit, worker):
    listing = bootstrap()
    if mode == "bootstrap":
        return
    if mode == "tables":
        transfer(DATA / "native", [798, 875, 890, 899, 905], listing, 10 * GIB)
        return
    complete = imported()
    pending = None
    count = 0
    for j in range(12):
        for kind, idx in [("journals", 136 + j * 6), ("files", 4 + j * 6)]:
            if mode not in ("all", "status", kind):
                continue
            name = Path(listing[idx][0]).name
            if mode == "status":
                print(idx, name, complete.get(name, "pending"))
                continue
            if name in complete:
                continue
            if limit and count >= limit:
                if pending:
                    print(pending.result(), "new records", flush=True)
                return
            # Isolate control files so boundary pieces cannot damage another shard.
            folder = DATA / ("shards" if idx == 136 else f"shard-{idx}")
            headroom = 15 * GIB
            print("Preparing", name, flush=True)
            (path,) = transfer(
                folder,
                [idx],
                listing,
                headroom + (6 * GIB if pending and not pending.done() else 0),
            )
            if pending:
                print(pending.result(), "new records", flush=True)
            if shutil.disk_usage(DATA).free < headroom:
                raise OSError("Need 15 GiB free for index build and working space")
            print("Importing", path, flush=True)
            pending = worker.submit(native_aa.import_shard, path)
            count += 1
    if pending:
        print(pending.result(), "new records", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "mode", choices=["bootstrap", "tables", "status", "all", "files", "journals"]
    )
    parser.add_argument("--limit", type=int, help="Stop after this many new shards")
    args = parser.parse_args()
    try:
        sync(args.mode, args.limit)
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        sys.exit(str(e))
