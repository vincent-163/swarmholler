#!/usr/bin/env python3
"""Piece-level priority & garbage-collection maintainer for Anna's Archive torrents in rust-qbit.

Policy implemented:
1. Piece priorities (per torrent with metadata):
   - Swarmholler pinned pieces (historically read/downloaded by user) -> Highest (7)
   - Pieces with 0 peers offering them                                -> Normal  (4)
   - Pieces with 1 peer offering them                                 -> Low     (1)
   - Pieces with >= 2 peers offering them                             -> Don't download (0)
2. Disk Garbage Collection (when disk used > `--gc-threshold-tib`, default 70 TiB):
   - ONLY deletes pieces that:
       * are currently downloaded on disk (`have == true`),
       * are marked Don't Download (`prio == 0`),
       * are NOT Swarmholler-pinned, AND
       * currently have AT LEAST `--gc-min-peers` (default 3) peers offering them!
   - Prioritizes reclaiming pieces with the HIGHEST upload count (`upload_count` desc) first.
   - Explicitly invokes `POST /api/v2/torrents/prunePieces` (rust-qbit never auto-deletes).
3. Disk Safety Brake (when disk used > `--pause-threshold-tib`, default 100 TiB):
   - Pauses downloads via `POST /api/v2/transfer/setDownloadsPaused` while keeping seeding
     and peer piece observation alive; automatically resumes once usage drops below hysteresis.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import qbit_backend

PRIO_SKIP = 0
PRIO_LOW = 1
PRIO_NORMAL = 4
PRIO_MAX = 7

TIB = 1024**4


@dataclass
class PeerSnapshot:
    have_ranges: list[list[int]]
    last_seen: float


def disk_used_bytes(path: str) -> tuple[int, int, int]:
    """Return `(used_bytes, total_bytes, avail_bytes)` matching `df` on Linux."""
    st = os.statvfs(path)
    total = st.f_blocks * st.f_frsize
    free = st.f_bfree * st.f_frsize
    avail = st.f_bavail * st.f_frsize
    used = total - free
    return used, total, avail


def expand_ranges_to_counts(
    peer_snapshots: dict[str, PeerSnapshot], num_pieces: int
) -> list[int]:
    """Compute exact per-piece count of distinct observed peers offering each piece."""
    if num_pieces <= 0 or not peer_snapshots:
        return [0] * max(0, num_pieces)
    # Difference-array sweep: O(total_ranges + num_pieces) — handles 100k pieces in <2 ms!
    diff = [0] * (num_pieces + 1)
    for snap in peer_snapshots.values():
        for r in snap.have_ranges:
            s = max(0, int(r[0]))
            e = min(num_pieces - 1, int(r[1]))
            if s <= e:
                diff[s] += 1
                diff[e + 1] -= 1
    counts = [0] * num_pieces
    cur = 0
    for i in range(num_pieces):
        cur += diff[i]
        counts[i] = cur
    return counts


def compute_desired_prio_rle(
    num_pieces: int,
    peer_counts: list[int],
    pinned: set[int],
    *,
    has_peer_observations: bool,
    tracker_seeds: int,
) -> list[list[int]]:
    """Compute compact RLE `[[start, end, prio], ...]` from peer counts and Swarmholler/metadata pins."""
    if num_pieces <= 0:
        return []

    # Sentinel -1 means the ENTIRE torrent is pinned (e.g. metadata torrents) -> Highest (7)
    if -1 in pinned:
        return [[0, num_pieces - 1, PRIO_MAX]]

    if not has_peer_observations:
        # No connected peers observed recently: use tracker seed count as safe prior
        # so we don't blindly flood 25k healthy torrents before connecting to peers.
        if tracker_seeds >= 2:
            base_prio = PRIO_SKIP
        elif tracker_seeds == 1:
            base_prio = PRIO_LOW
        else:
            # 0 seeds reported (or not yet announced): keep Don't Download if tracker unknown (-1),
            # or Normal if tracker confirmed 0 seeds.
            base_prio = PRIO_NORMAL if tracker_seeds == 0 else PRIO_SKIP
        if not pinned:
            return [[0, num_pieces - 1, base_prio]]
        prios = [base_prio] * num_pieces
        for p in pinned:
            if 0 <= p < num_pieces:
                prios[p] = PRIO_MAX
    else:
        prios = [PRIO_SKIP] * num_pieces
        for i in range(num_pieces):
            if i in pinned:
                prios[i] = PRIO_MAX
            else:
                c = peer_counts[i]
                if c <= 0:
                    prios[i] = PRIO_NORMAL
                elif c == 1:
                    prios[i] = PRIO_LOW
                else:
                    prios[i] = PRIO_SKIP

    # Run-length encode
    rle: list[list[int]] = []
    start = 0
    cur = prios[0]
    for i in range(1, num_pieces):
        v = prios[i]
        if v != cur:
            rle.append([start, i - 1, cur])
            start = i
            cur = v
    rle.append([start, num_pieces - 1, cur])
    return rle


def compute_rle_diff(
    cur_rle: list[list[int]], desired_rle: list[list[int]], num_pieces: int
) -> list[list[int]]:
    """Return minimal RLE ranges that differ from `cur_rle` (empty list if identical)."""
    if cur_rle == desired_rle:
        return []
    # If desired is uniform (1 range covering all pieces), sending 1 range is already optimal
    if len(desired_rle) <= 4:
        return desired_rle
    cur = [0] * num_pieces
    for s, e, p in cur_rle:
        for i in range(max(0, s), min(num_pieces, e + 1)):
            cur[i] = p
    out: list[list[int]] = []
    for s, e, p in desired_rle:
        run_s = None
        for i in range(max(0, s), min(num_pieces, e + 1)):
            if cur[i] != p:
                if run_s is None:
                    run_s = i
            elif run_s is not None:
                out.append([run_s, i - 1, p])
                run_s = None
        if run_s is not None:
            out.append([run_s, min(num_pieces - 1, e), p])
    return out


def ranges_to_spec(indices: list[int]) -> str:
    if not indices:
        return ""
    s_idx = sorted(set(indices))
    parts = []
    start = prev = s_idx[0]
    for x in s_idx[1:]:
        if x == prev + 1:
            prev = x
        else:
            parts.append(f"{start}-{prev}" if start != prev else str(start))
            start = prev = x
    parts.append(f"{start}-{prev}" if start != prev else str(start))
    return "|".join(parts)


class AnnaMaintainer:
    def __init__(
        self,
        client: qbit_backend.QBitClient,
        *,
        categories: set[str],
        disk_path: str,
        gc_threshold_tib: float,
        gc_target_tib: float,
        pause_threshold_tib: float,
        resume_threshold_tib: float,
        gc_min_peers: int,
        peer_ttl_sec: float,
        dry_run: bool = False,
    ):
        self.client = client
        self.categories = categories
        self.disk_path = disk_path
        self.gc_threshold_bytes = int(gc_threshold_tib * TIB)
        self.gc_target_bytes = int(gc_target_tib * TIB)
        self.pause_threshold_bytes = int(pause_threshold_tib * TIB)
        self.resume_threshold_bytes = int(resume_threshold_tib * TIB)
        self.gc_min_peers = gc_min_peers
        self.peer_ttl_sec = peer_ttl_sec
        self.dry_run = dry_run
        # Per-torrent rolling cache of peer piece lists: {btih: {peer_addr: PeerSnapshot}}
        self.peer_cache: dict[str, dict[str, PeerSnapshot]] = defaultdict(dict)

    def _update_peer_cache(self, btih: str, peer_pieces_resp: dict[str, Any], now: float) -> dict[str, PeerSnapshot]:
        cache = self.peer_cache[btih]
        # Expire stale peers
        stale = [addr for addr, snap in cache.items() if now - snap.last_seen > self.peer_ttl_sec]
        for addr in stale:
            del cache[addr]
        # Merge live peers
        for addr, pinfo in (peer_pieces_resp.get("peers") or {}).items():
            ranges = pinfo.get("have_ranges") or []
            cache[addr] = PeerSnapshot(have_ranges=ranges, last_seen=now)
        return cache

    def run_once(self) -> dict[str, Any]:
        now = time.monotonic()
        pins_by_hash = qbit_backend.load_pinned_pieces()
        torrents = self.client.get_json("/api/v2/torrents/info")
        managed = [
            t
            for t in torrents
            if not t.get("private") and t.get("category") in self.categories
        ]

        updated_torrents = 0
        observed_torrents = 0
        pinned_torrents = 0

        # 1. Update piece priorities for managed torrents that have metadata and either:
        #    - connected peers > 0, OR
        #    - cached recent peers > 0, OR
        #    - pinned Swarmholler pieces, OR
        #    - tracker seed count changed / not yet evaluated
        for t in managed:
            if not t.get("has_metadata"):
                continue
            btih = t["hash"].lower()
            live_peers = int(t.get("num_seeds", 0)) + int(t.get("num_leechs", 0))
            pinned = pins_by_hash.get(btih, set())
            if pinned:
                pinned_torrents += 1

            # Only hit peerPieces when there are live peers or we have cached peers to refresh/expire
            if live_peers > 0 or btih in self.peer_cache:
                try:
                    pp_resp = self.client.get_peer_pieces(btih, fmt="ranges")
                except Exception:
                    continue
                cache = self._update_peer_cache(btih, pp_resp, now)
                num_pieces = int(pp_resp.get("num_pieces", 0))
                if num_pieces <= 0:
                    continue
                has_obs = len(cache) > 0
                if has_obs:
                    observed_torrents += 1
                counts = expand_ranges_to_counts(cache, num_pieces)
            else:
                # No live or cached peers: only inspect piecePrio if pinned or torrent has tracker info
                if not pinned and int(t.get("num_complete", 0)) >= 2 and int(t.get("size", 0)) == 0:
                    continue
                try:
                    compact = self.client.get_piece_prio_compact(btih)
                except Exception:
                    continue
                num_pieces = int(compact.get("num_pieces", 0))
                if num_pieces <= 0:
                    continue
                has_obs = False
                counts = []
                cur_rle = compact.get("prio_rle") or []
                tracker_seeds = int(t.get("num_complete", -1))
                # Only treat tracker_seeds=0 as confirmed 0 if a tracker is actually known
                if tracker_seeds == 0 and not t.get("tracker"):
                    tracker_seeds = -1
                desired_rle = compute_desired_prio_rle(
                    num_pieces,
                    counts,
                    pinned,
                    has_peer_observations=False,
                    tracker_seeds=tracker_seeds,
                )
                diff = compute_rle_diff(cur_rle, desired_rle, num_pieces)
                if diff and not self.dry_run:
                    try:
                        self.client.set_piece_prio_ranges(btih, diff)
                        updated_torrents += 1
                    except Exception as exc:
                        print(f"[warn] piecePrio update failed for {btih}: {exc}", file=sys.stderr)
                continue

            try:
                compact = self.client.get_piece_prio_compact(btih)
            except Exception:
                continue
            cur_rle = compact.get("prio_rle") or []
            tracker_seeds = int(t.get("num_complete", -1))
            desired_rle = compute_desired_prio_rle(
                num_pieces,
                counts,
                pinned,
                has_peer_observations=has_obs,
                tracker_seeds=tracker_seeds,
            )
            diff = compute_rle_diff(cur_rle, desired_rle, num_pieces)
            if diff:
                if not self.dry_run:
                    try:
                        self.client.set_piece_prio_ranges(btih, diff)
                        updated_torrents += 1
                    except Exception as exc:
                        print(f"[warn] piecePrio update failed for {btih}: {exc}", file=sys.stderr)
                else:
                    updated_torrents += 1

        # 2. Check disk usage against 70 TiB GC threshold and 100 TiB pause threshold
        used_b, total_b, avail_b = disk_used_bytes(self.disk_path)
        used_tib = used_b / TIB

        gc_pruned_pieces = 0
        gc_reclaimed_bytes = 0
        gc_eligible_candidates = 0

        if used_b > self.gc_threshold_bytes:
            need_reclaim = max(0, used_b - self.gc_target_bytes)
            gc_pruned_pieces, gc_reclaimed_bytes, gc_eligible_candidates = self._run_gc(
                managed, pins_by_hash, need_reclaim, now
            )
            # Re-check disk space after GC
            used_b, total_b, avail_b = disk_used_bytes(self.disk_path)
            used_tib = used_b / TIB

        # 3. Enforce >100 TiB download pause / <99 TiB resume
        dl_paused = self.client.get_downloads_paused()
        if used_b > self.pause_threshold_bytes and not dl_paused:
            print(
                f"[BRAKE] Disk used {used_tib:.2f} TiB > {self.pause_threshold_bytes / TIB:.1f} TiB -> pausing downloads!",
                flush=True,
            )
            if not self.dry_run:
                self.client.set_downloads_paused(True)
                dl_paused = True
        elif used_b < self.resume_threshold_bytes and dl_paused:
            print(
                f"[RESUME] Disk used {used_tib:.2f} TiB < {self.resume_threshold_bytes / TIB:.1f} TiB -> resuming downloads!",
                flush=True,
            )
            if not self.dry_run:
                self.client.set_downloads_paused(False)
                dl_paused = False

        return {
            "managed_torrents": len(managed),
            "observed_torrents": observed_torrents,
            "pinned_torrents": pinned_torrents,
            "updated_torrents": updated_torrents,
            "disk_used_tib": round(used_tib, 3),
            "disk_avail_tib": round(avail_b / TIB, 3),
            "gc_eligible_candidates": gc_eligible_candidates,
            "gc_pruned_pieces": gc_pruned_pieces,
            "gc_reclaimed_bytes": gc_reclaimed_bytes,
            "downloads_paused": dl_paused,
        }

    def _run_gc(
        self,
        managed: list[dict[str, Any]],
        pins_by_hash: dict[str, set[int]],
        target_reclaim_bytes: int,
        now: float,
    ) -> tuple[int, int, int]:
        """Collect all `have && prio==0 && !pinned && peer_count >= gc_min_peers` pieces,
        sort by highest `upload_count` descending, and explicitly prune via rust-qbit API."""
        # Each candidate: (upload_count, uploaded_bytes, piece_len, btih, piece_idx)
        candidates: list[tuple[float, int, int, str, int]] = []

        for t in managed:
            if not t.get("has_metadata"):
                continue
            # Quick check: skip torrents with zero data downloaded on disk
            # Note: `completed` is completed_wanted_bytes, so also check `progress` or pieceUploads
            btih = t["hash"].lower()
            try:
                uploads_resp = self.client.get_piece_uploads(btih, prunable=True)
            except Exception:
                continue
            prunable = uploads_resp.get("pieces") or []
            if not prunable:
                continue

            # Fetch live peer piece list to strictly verify `peer_count >= gc_min_peers` (3)!
            try:
                pp_resp = self.client.get_peer_pieces(btih, fmt="ranges")
            except Exception:
                continue
            cache = self._update_peer_cache(btih, pp_resp, now)
            if len(cache) < self.gc_min_peers:
                continue
            num_pieces = int(pp_resp.get("num_pieces", 0))
            counts = expand_ranges_to_counts(cache, num_pieces)
            pinned = pins_by_hash.get(btih, set())
            if -1 in pinned:
                continue

            for p in prunable:
                pidx = int(p["index"])
                if pidx in pinned:
                    continue
                if pidx >= num_pieces or counts[pidx] < self.gc_min_peers:
                    continue
                candidates.append(
                    (
                        float(p.get("upload_count", 0.0)),
                        int(p.get("uploaded_bytes", 0)),
                        int(p.get("piece_len", 0)),
                        btih,
                        pidx,
                    )
                )

        if not candidates:
            return 0, 0, 0

        # Prioritize reclaiming pieces with the HIGHEST upload count first!
        candidates.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)

        pruned_total = 0
        reclaimed_total = 0

        # Group into small chunks preserving priority order so we stop promptly once target reached
        i = 0
        n = len(candidates)
        while i < n and reclaimed_total < target_reclaim_bytes:
            # Take up to 32 highest-ranked pieces and batch by torrent
            chunk = candidates[i : i + 32]
            i += 32
            by_hash: dict[str, list[int]] = defaultdict(list)
            for _, _, _, btih, pidx in chunk:
                by_hash[btih].append(pidx)
            for btih, pidxs in by_hash.items():
                if reclaimed_total >= target_reclaim_bytes:
                    break
                spec = ranges_to_spec(pidxs)
                if self.dry_run:
                    pruned_total += len(pidxs)
                    continue
                try:
                    res = self.client.prune_pieces(btih, pieces=spec)
                    pruned_total += int(res.get("pruned_pieces", 0))
                    reclaimed_total += int(res.get("reclaimed_bytes", 0))
                except Exception as exc:
                    print(f"[warn] prunePieces failed for {btih}: {exc}", file=sys.stderr)

        return pruned_total, reclaimed_total, len(candidates)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--categories",
        default="anna",
        help="Comma-separated rust-qbit categories managed by this daemon",
    )
    parser.add_argument("--disk-path", default="/mnt/disk")
    parser.add_argument("--gc-threshold-tib", type=float, default=70.0)
    parser.add_argument("--gc-target-tib", type=float, default=69.0)
    parser.add_argument("--pause-threshold-tib", type=float, default=100.0)
    parser.add_argument("--resume-threshold-tib", type=float, default=99.0)
    parser.add_argument(
        "--gc-min-peers",
        type=int,
        default=3,
        help="Minimum peers offering a piece required before GC is allowed to delete it",
    )
    parser.add_argument(
        "--peer-ttl",
        type=float,
        default=600.0,
        help="Seconds to retain recently observed peer bitfields",
    )
    parser.add_argument("--interval", type=float, default=60.0)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    cats = {c.strip() for c in args.categories.split(",") if c.strip()}
    client = qbit_backend.get_client()
    client.login()

    maintainer = AnnaMaintainer(
        client,
        categories=cats,
        disk_path=args.disk_path,
        gc_threshold_tib=args.gc_threshold_tib,
        gc_target_tib=args.gc_target_tib,
        pause_threshold_tib=args.pause_threshold_tib,
        resume_threshold_tib=args.resume_threshold_tib,
        gc_min_peers=args.gc_min_peers,
        peer_ttl_sec=args.peer_ttl,
        dry_run=args.dry_run,
    )

    while True:
        t0 = time.monotonic()
        try:
            summary = maintainer.run_once()
            dt = time.monotonic() - t0
            print(
                f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] "
                f"managed={summary['managed_torrents']} obs={summary['observed_torrents']} "
                f"pinned={summary['pinned_torrents']} updated={summary['updated_torrents']} "
                f"disk={summary['disk_used_tib']:.2f}TiB(avail={summary['disk_avail_tib']:.2f}TiB) "
                f"gc={summary['gc_pruned_pieces']}/{summary['gc_eligible_candidates']} "
                f"freed={summary['gc_reclaimed_bytes']/1073741824:.2f}GiB "
                f"dl_paused={summary['downloads_paused']} ({dt:.1f}s)",
                flush=True,
            )
        except Exception as exc:
            print(f"[error] cycle failed: {exc}", file=sys.stderr, flush=True)
        if args.once:
            return 0
        time.sleep(max(5.0, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
