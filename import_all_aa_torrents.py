#!/usr/bin/env python3
"""Import all Anna's Archive torrents from `torrents.json` into rust-qbit with all pieces set to Don't Download (0).

Supports:
1. Fast batch magnet import (all non-obsolete data torrents from `aa-index/torrents.json`),
   automatically adding standard public trackers and `wanted_pieces=none` (priority 0).
2. Reusing any local `.torrent` manifests in `manifests/` or `BT_backup/`.
3. Optional `--reset-existing` flag to set existing Anna's Archive data torrents
   (e.g. `ator-hmsmr`) to `priority=0` (Don't Download) so `aa_maintainer.py` manages them cleanly.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.parse
from pathlib import Path

import qbit_backend

ROOT = Path(__file__).resolve().parent
DEFAULT_INVENTORY = ROOT / "aa-index" / "torrents.json"

EXTRA_TRACKERS = [
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.stealth.si:80/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://explodie.org:6969/announce",
    "http://tracker.opentrackr.org:1337/announce",
]


def build_magnet(entry: dict) -> str:
    btih = entry["btih"].lower()
    base = entry.get("magnet_link") or f"magnet:?xt=urn:btih:{btih}"
    if "dn=" not in base and entry.get("display_name"):
        base += "&dn=" + urllib.parse.quote(entry["display_name"].removesuffix(".torrent"))
    for tr in EXTRA_TRACKERS:
        if tr not in base and urllib.parse.quote(tr, safe="") not in base:
            base += "&tr=" + urllib.parse.quote(tr, safe="")
    return base


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inventory", type=Path, default=DEFAULT_INVENTORY)
    parser.add_argument("--category", default="anna-all")
    parser.add_argument("--save-path", default="/mnt/disk/annas-archive/ator")
    parser.add_argument("--batch-size", type=int, default=250)
    parser.add_argument(
        "--include-obsolete",
        action="store_true",
        help="Also import obsolete torrents from torrents.json",
    )
    parser.add_argument(
        "--include-metadata",
        action="store_true",
        help="Also import metadata torrents (normally handled separately)",
    )
    parser.add_argument(
        "--reset-existing-cats",
        default="",
        help="Comma-separated existing categories whose piece priorities should be reset to 0 (skip) before maintainer takes over",
    )
    parser.add_argument(
        "--limit", type=int, default=0, help="Optional cap on number of torrents to import (0 = all)"
    )
    args = parser.parse_args()

    if not args.inventory.is_file():
        print(f"ERROR: Inventory not found: {args.inventory}", file=sys.stderr)
        return 1

    entries = json.loads(args.inventory.read_bytes())
    client = qbit_backend.get_client()
    client.login()

    # Ensure target category exists
    try:
        client.post_form(
            "/api/v2/torrents/createCategory",
            {"category": args.category, "savePath": args.save_path},
        )
    except Exception:
        pass

    existing_info = client.get_json("/api/v2/torrents/info")
    existing_hashes = {t["hash"].lower(): t for t in existing_info}
    print(f"Currently in rust-qbit: {len(existing_hashes)} torrents", flush=True)

    # Optionally reset existing Anna's Archive data categories to priority=0 (skip all)
    if args.reset_existing_cats.strip():
        reset_cats = {c.strip() for c in args.reset_existing_cats.split(",") if c.strip()}
        pins = qbit_backend.load_pinned_pieces()
        reset_count = 0
        for h, t in existing_hashes.items():
            if t.get("category") not in reset_cats:
                continue
            if not t.get("has_metadata"):
                try:
                    client.set_piece_prio(h, pieces="none", priority=0, exclusive=True)
                    reset_count += 1
                except Exception:
                    pass
                continue
            try:
                client.set_piece_prio(h, pieces="all", priority=0, exclusive=True)
                # Re-pin any Swarmholler pieces at highest priority (7)
                if h in pins and pins[h]:
                    spec = "|".join(str(p) for p in sorted(pins[h]))
                    client.set_piece_prio(h, pieces=spec, priority=7, exclusive=False)
                reset_count += 1
            except Exception as exc:
                print(f"warn reset {h}: {exc}", file=sys.stderr)
        print(f"Reset {reset_count} existing torrents in {sorted(reset_cats)} to Don't Download (0)", flush=True)

    # Filter new torrents to import
    to_add = []
    seen_btih = set(existing_hashes.keys())
    for e in entries:
        h = e.get("btih", "").lower()
        if len(h) != 40 or h in seen_btih:
            continue
        if not args.include_obsolete and e.get("obsolete"):
            continue
        if not args.include_metadata and e.get("is_metadata"):
            continue
        seen_btih.add(h)
        to_add.append(e)

    if args.limit > 0:
        to_add = to_add[: args.limit]

    print(
        f"Importing {len(to_add)} new Anna's Archive torrents into category={args.category!r} "
        f"(save_path={args.save_path!r}, wanted_pieces=none)...",
        flush=True,
    )

    t0 = time.monotonic()
    added_total = 0
    failed_total = 0
    manifests_dir = ROOT / "manifests"

    for i in range(0, len(to_add), args.batch_size):
        batch = to_add[i : i + args.batch_size]
        magnets = []
        for e in batch:
            h = e["btih"].lower()
            local_tor = manifests_dir / f"{h}.torrent"
            if local_tor.is_file():
                try:
                    res = client.add_torrent_file(
                        local_tor.read_bytes(),
                        local_tor.name,
                        wanted_pieces="none",
                        forced=False,
                        category=args.category,
                        save_path=args.save_path,
                    )
                    added_total += int(res.get("success_count", 0))
                    failed_total += int(res.get("failure_count", 0))
                    continue
                except Exception:
                    pass
            magnets.append(build_magnet(e))

        if magnets:
            res = client.add_magnet(
                "\n".join(magnets),
                wanted_pieces="none",
                forced=False,
                category=args.category,
                save_path=args.save_path,
            )
            added_total += int(res.get("success_count", 0))
            failed_total += int(res.get("failure_count", 0))

        done = min(i + args.batch_size, len(to_add))
        if done % 2000 == 0 or done == len(to_add):
            dt = time.monotonic() - t0
            print(
                f"Progress: {done}/{len(to_add)} processed | added={added_total} failed={failed_total} ({dt:.1f}s)",
                flush=True,
            )

    print(f"Import complete: added={added_total}, failed={failed_total}", flush=True)
    return 0 if failed_total == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
