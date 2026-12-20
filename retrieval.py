"""Fetch one catalogued file into a private staging directory."""

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from bencode_torrent import parse_torrent_file
from manifests import verify
import qbit_backend


def select(path, hit):
    if hit.get("match_hash"):
        from archive_map import entries

        matches = [
            (i, size)
            for i, size, digest, _ in entries(path, hit["btih"])
            if digest == hit["md5"]
        ]
        if len(matches) != 1:
            raise ValueError("No unique MD5 in this release")
        return matches[0]
    if hit.get("native_file"):
        listing = verify(path, hit["btih"])
        filename = re.escape(hit["native_file"].removeprefix("./").encode())
        matches = re.findall(
            rb"^ *([0-9]+)\|\./(?:[^\r\n]*/)?"
            + filename
            + rb"\r?\n *\|[^\r\n]*\(([0-9,]+)\)\r?$",
            listing,
            re.M,
        )
        if len(matches) != 1:
            raise ValueError("No unique native filename in release")
        return int(matches[0][0]), int(matches[0][1].replace(b",", b""))
    if "group_name" in hit:
        from archive_map import select as select_hash

        return select_hash(path, hit)
    listing = verify(path, hit["btih"])
    source_id = (
        re.escape(hit["file_aacid"].encode())
        if hit.get("file_aacid")
        else str(int(hit["source_id"])).encode()
    )
    matches = re.findall(
        rb"^ *([0-9]+)\|\./[^\r\n]*/"
        + source_id
        + rb"\r?\n *\|[^\r\n]*\(([0-9,]+)\)\r?$",
        listing,
        re.M,
    )
    if len(matches) != 1:
        raise ValueError(
            "No unique file path for this source ID. Refusing to download a whole release."
        )
    index, length = matches[0]
    return int(index), int(length.replace(b",", b""))


def destination(hit, folder):
    md5 = hit["md5"]
    if not re.fullmatch("[0-9a-f]{32}", md5):
        raise ValueError("Invalid catalog MD5")
    ext = (hit.get("format") or "").lower()
    if ext not in {
        "pdf",
        "epub",
        "mobi",
        "djvu",
        "djv",
        "fb2",
        "fb2.zip",
        "azw",
        "azw3",
        "txt",
        "rtf",
        "lit",
        "cbz",
        "cbr",
        "zip",
        "doc",
        "docx",
        "chm",
        "odt",
    }:
        ext = "bin"
    return folder / (md5 + "." + ext)


def transfer(path, index, stage, timeout, local=False):
    stage = stage.resolve()
    payload = stage / "book"
    if not local and qbit_backend.backend_mode() == "qbit":
        manifest = parse_torrent_file(path)
        entry = manifest.file_by_index(index)
        client = qbit_backend.get_client()
        return client.fetch_byte_range(
            Path(path),
            manifest.btih,
            entry.offset,
            entry.length,
            payload,
            timeout=timeout,
        )
    options = (
        [
            "--disable-ipv6=true",
            "--enable-dht=false",
            "--enable-dht6=false",
            "--enable-peer-exchange=false",
            "--interface=127.0.0.1",
        ]
        if local
        else ["--enable-dht=true"]
    )
    subprocess.run(
        [
            "aria2c",
            "--no-conf",
            "--file-allocation=none",
            "--seed-time=0",
            "--allow-overwrite=false",
            "--auto-file-renaming=false",
            "--bt-enable-lpd=false",
            "--follow-torrent=false",
            "--follow-metalink=false",
            "--enable-mmap=false",
            "--summary-interval=15",
            f"--dir={stage}",
            f"--select-file={index}",
            f"--index-out={index}=book",
            *options,
            str(path.resolve()),
        ],
        check=True,
        timeout=timeout,
    )
    return payload


def download(path, hit, folder, timeout=600, *, local=False):
    target = destination(hit, folder)
    if target.exists() or target.is_symlink():
        raise FileExistsError(f"Already exists: {target}")
    # Support direct sub-file byte-offset retrieval (e.g. Anna's Archive torrents_byteoffsets
    # or pilimi-zlib2 .tar.index.sqlite!)
    byte_off = hit.get("byte_offset")
    byte_len = hit.get("byte_length")
    if (
        (byte_off is None or byte_len is None)
        and not local
        and qbit_backend.backend_mode() == "qbit"
        and hit.get("name")
        and hit.get("source_id") is not None
    ):
        import aa_local

        resolved = aa_local.lookup_pilimi_tar_offset(hit["name"], hit["source_id"])
        if resolved is not None:
            byte_off, byte_len = resolved

    if byte_off is not None and byte_len is not None:
        offset = int(byte_off)
        size = int(byte_len)
        folder.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(folder).free < size + 512 * 1024**2:
            raise OSError("Insufficient space for this file and 512 MiB of headroom")
        with tempfile.TemporaryDirectory(dir=folder, prefix=".swarmholler-") as tmp:
            stage = Path(tmp).resolve()
            payload = stage / "book"
            client = qbit_backend.get_client()
            client.fetch_byte_range(
                Path(path) if path else None,
                hit["btih"],
                offset,
                size,
                payload,
                timeout=timeout,
            )
            if (
                payload.is_symlink()
                or not payload.is_file()
                or payload.stat().st_size != size
            ):
                raise ValueError("Selected byte range missing or wrong size")
            with payload.open("rb") as stream:
                digest = hashlib.file_digest(stream, "md5").hexdigest()
            if digest != hit["md5"]:
                raise ValueError("Catalog MD5 mismatch. Download discarded.")
            payload.chmod(0o600)
            os.link(payload, target)
        return target

    index, size = select(path, hit)
    folder.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(folder).free < size + 512 * 1024**2:
        raise OSError("Insufficient space for this file and 512 MiB of headroom")
    with tempfile.TemporaryDirectory(dir=folder, prefix=".swarmholler-") as tmp:
        stage = Path(tmp).resolve()
        payload = transfer(path, index, stage, timeout, local)
        if (
            payload.is_symlink()
            or not payload.is_file()
            or payload.stat().st_size != size
        ):
            raise ValueError("Selected file missing or wrong size")
        with payload.open("rb") as stream:
            digest = hashlib.file_digest(stream, "md5").hexdigest()
        if digest != hit["md5"]:
            raise ValueError("Catalog MD5 mismatch. Download discarded.")
        payload.chmod(0o600)
        os.link(payload, target)
    return target
