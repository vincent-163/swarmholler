"""Piece-selective BitTorrent backend for Swarmholler powered by rust-qbit.

Connects to a rust-qbit (or qBittorrent-compatible) HTTP API, selects ONLY
the exact pieces covering a requested file or byte range via
`/api/v2/torrents/piecePrio`, waits for those pieces to verify on disk, and
streams the exact byte range via `/api/v2/torrents/pieceData`.

Configuration is loaded from environment variables or an optional local
`swarmholler.local.json` file (ignored by git):
  SWARMHOLLER_BT_BACKEND     = "auto" | "qbit" | "aria2"  (default: "auto")
  SWARMHOLLER_QBIT_URL       = "http://127.0.0.1:8081"
  SWARMHOLLER_QBIT_USER      = "admin"
  SWARMHOLLER_QBIT_PASS      = "..."
  SWARMHOLLER_QBIT_CATEGORY  = "swarmholler"
  SWARMHOLLER_QBIT_SAVE_PATH = ""  (optional override)
  SWARMHOLLER_QBIT_KEEP_SEEDING = "0" | "1"
  SWARMHOLLER_BT_BACKUP_DIR  = ""  (optional local BT_backup path for instant .torrent lookup)
"""

from __future__ import annotations

import http.cookiejar
import json
import os
import shutil
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bencode_torrent import parse_torrent_bytes, parse_torrent_file

ROOT = Path(__file__).resolve().parent
LOCAL_CONFIG_PATH = ROOT / "swarmholler.local.json"
DEFAULT_PINS_DB = ROOT / "pinned_pieces.db"
CHUNK_SIZE = 8 * 1024 * 1024  # 8 MiB streaming reads from /api/v2/torrents/pieceData


def pins_db_path() -> Path:
    cfg = _load_local_config()
    raw = (os.environ.get("SWARMHOLLER_PINS_DB") or cfg.get("pins_db") or "").strip()
    return Path(raw) if raw else DEFAULT_PINS_DB


def record_pinned_pieces(
    btih: str,
    first_piece: int,
    last_piece: int,
    *,
    reason: str = "swarmholler",
    db_path: Path | None = None,
) -> None:
    """Persist historically requested/read Swarmholler pieces so the maintainer keeps them at highest priority (7)."""
    path = db_path or pins_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    now = int(time.time())
    with closing(sqlite3.connect(path, timeout=30)) as db:
        db.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS pinned_pieces(
                btih TEXT NOT NULL,
                piece_idx INTEGER NOT NULL,
                pinned_at INTEGER NOT NULL,
                reason TEXT NOT NULL,
                PRIMARY KEY(btih, piece_idx)
            ) WITHOUT ROWID;
            """
        )
        rows = [(btih.lower(), p, now, reason) for p in range(first_piece, last_piece + 1)]
        with db:
            db.executemany(
                "INSERT OR REPLACE INTO pinned_pieces(btih, piece_idx, pinned_at, reason) VALUES(?,?,?,?)",
                rows,
            )


def record_pinned_torrent(
    btih: str,
    *,
    reason: str = "metadata",
    db_path: Path | None = None,
) -> None:
    """Pin an ENTIRE torrent (sentinel piece_idx = -1) at highest priority (7) and exempt from GC."""
    record_pinned_pieces(btih, -1, -1, reason=reason, db_path=db_path)


def load_pinned_pieces(db_path: Path | None = None) -> dict[str, set[int]]:
    """Return `{btih: {piece_idx, ...}}` for all historically pinned pieces (`-1` = whole torrent)."""
    path = db_path or pins_db_path()
    if not path.is_file():
        return {}
    out: dict[str, set[int]] = {}
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        for btih, pidx in db.execute("SELECT btih, piece_idx FROM pinned_pieces"):
            out.setdefault(btih, set()).add(int(pidx))
    return out


def _load_local_config() -> dict[str, Any]:
    if LOCAL_CONFIG_PATH.is_file():
        try:
            return json.loads(LOCAL_CONFIG_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
    return {}


@dataclass(frozen=True)
class QBitConfig:
    url: str
    username: str
    password: str
    category: str = "swarmholler"
    save_path: str = ""
    keep_seeding: bool = False
    bt_backup_dir: str = ""

    @classmethod
    def from_env(cls) -> QBitConfig | None:
        cfg = _load_local_config()
        url = (
            os.environ.get("SWARMHOLLER_QBIT_URL")
            or cfg.get("qbit_url")
            or ""
        ).strip().rstrip("/")
        if not url:
            return None
        return cls(
            url=url,
            username=(
                os.environ.get("SWARMHOLLER_QBIT_USER")
                or cfg.get("qbit_user")
                or "admin"
            ),
            password=(
                os.environ.get("SWARMHOLLER_QBIT_PASS")
                or cfg.get("qbit_pass")
                or ""
            ),
            category=(
                os.environ.get("SWARMHOLLER_QBIT_CATEGORY")
                or cfg.get("qbit_category")
                or "swarmholler"
            ),
            save_path=(
                os.environ.get("SWARMHOLLER_QBIT_SAVE_PATH")
                or cfg.get("qbit_save_path")
                or ""
            ),
            keep_seeding=str(
                os.environ.get("SWARMHOLLER_QBIT_KEEP_SEEDING")
                or cfg.get("qbit_keep_seeding")
                or "0"
            ).lower()
            in ("1", "true", "yes"),
            bt_backup_dir=(
                os.environ.get("SWARMHOLLER_BT_BACKUP_DIR")
                or cfg.get("bt_backup_dir")
                or ""
            ),
        )


def backend_mode() -> str:
    cfg = _load_local_config()
    mode = (
        os.environ.get("SWARMHOLLER_BT_BACKEND")
        or cfg.get("bt_backend")
        or "auto"
    ).strip().lower()
    if mode in ("qbit", "aria2"):
        return mode
    if QBitConfig.from_env() is not None:
        return "qbit"
    return "aria2" if shutil.which("aria2c") else "qbit"


def is_piece_range_covered(
    have_ranges: list[list[int]] | list[tuple[int, int]],
    first_piece: int,
    last_piece: int,
) -> bool:
    """Return True iff every piece in `[first_piece, last_piece]` is covered by `have_ranges`."""
    if first_piece > last_piece:
        return True
    cur = first_piece
    for start, end in sorted((int(a), int(b)) for a, b in have_ranges):
        if end < cur:
            continue
        if start > cur:
            return False
        cur = end + 1
        if cur > last_piece:
            return True
    return cur > last_piece


def _build_multipart(
    fields: list[tuple[str, str]],
    files: list[tuple[str, str, bytes, str]],
) -> tuple[bytes, str]:
    boundary = "----SwarmhollerBoundary" + uuid.uuid4().hex
    parts: list[bytes] = []
    for name, value in fields:
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode("utf-8")
        )
    for name, filename, payload, mime in files:
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
            f"Content-Type: {mime}\r\n\r\n".encode("utf-8")
            + payload
            + b"\r\n"
        )
    parts.append(f"--{boundary}--\r\n".encode("ascii"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class QBitClient:
    """Minimal zero-dependency HTTP client for rust-qbit / qBittorrent v2 API."""

    def __init__(self, config: QBitConfig):
        self.config = config
        self._cj = http.cookiejar.CookieJar()
        # Bypass system HTTP proxies for direct LAN/loopback rust-qbit API calls
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(self._cj),
        )
        self._logged_in = False

    def login(self) -> None:
        data = urllib.parse.urlencode(
            {"username": self.config.username, "password": self.config.password}
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{self.config.url}/api/v2/auth/login",
            data=data,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        with self._opener.open(req, timeout=15) as resp:
            body = resp.read().decode("utf-8", "replace").strip()
            if resp.status != 200 or body.lower().startswith("fails"):
                raise RuntimeError(f"rust-qbit login failed: {body}")
        self._logged_in = True

    def _request(
        self,
        method: str,
        path: str,
        *,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 30,
    ) -> bytes:
        if not self._logged_in:
            self.login()
        url = f"{self.config.url}{path}"
        hdrs = dict(headers or {})
        for attempt in range(2):
            req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
            try:
                with self._opener.open(req, timeout=timeout) as resp:
                    return resp.read()
            except urllib.error.HTTPError as exc:
                if exc.code == 403 and attempt == 0:
                    self.login()
                    continue
                detail = exc.read().decode("utf-8", "replace")
                raise RuntimeError(
                    f"rust-qbit {method} {path} failed ({exc.code}): {detail}"
                ) from exc
        raise RuntimeError(f"rust-qbit {method} {path} failed after re-login")

    def get_json(self, path: str, timeout: float = 30) -> Any:
        return json.loads(self._request("GET", path, timeout=timeout).decode("utf-8"))

    def post_form(
        self, path: str, params: dict[str, str], timeout: float = 30
    ) -> bytes:
        data = urllib.parse.urlencode(params).encode("utf-8")
        return self._request(
            "POST",
            path,
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=timeout,
        )

    def get_torrent(self, btih: str) -> dict[str, Any] | None:
        rows = self.get_json(f"/api/v2/torrents/info?hashes={btih.lower()}")
        return rows[0] if rows else None

    def get_piece_prio_compact(self, btih: str) -> dict[str, Any]:
        return self.get_json(
            f"/api/v2/torrents/piecePrio?hash={btih.lower()}&compact=1"
        )

    def set_piece_prio(
        self,
        btih: str,
        *,
        pieces: str | None = None,
        offset: int | None = None,
        length: int | None = None,
        priority: int = 1,
        exclusive: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, str] = {
            "hash": btih.lower(),
            "priority": str(priority),
            "exclusive": "1" if exclusive else "0",
        }
        if offset is not None and length is not None:
            params["offset"] = str(offset)
            params["length"] = str(length)
        elif pieces is not None:
            params["pieces"] = pieces
        raw = self.post_form("/api/v2/torrents/piecePrio", params)
        return json.loads(raw.decode("utf-8"))

    def set_piece_prio_ranges(
        self, btih: str, ranges: list[list[int] | tuple[int, int, int]]
    ) -> dict[str, Any]:
        payload = json.dumps({"hash": btih.lower(), "ranges": ranges}).encode("utf-8")
        raw = self._request(
            "POST",
            "/api/v2/torrents/piecePrio",
            data=payload,
            headers={"Content-Type": "application/json"},
            timeout=60,
        )
        return json.loads(raw.decode("utf-8"))

    def get_peer_pieces(self, btih: str, fmt: str = "ranges") -> dict[str, Any]:
        return self.get_json(
            f"/api/v2/torrents/peerPieces?hash={btih.lower()}&format={fmt}"
        )

    def get_piece_uploads(
        self, btih: str, *, prunable: bool = False, show_all: bool = False
    ) -> dict[str, Any]:
        q = f"/api/v2/torrents/pieceUploads?hash={btih.lower()}"
        if prunable:
            q += "&prunable=1"
        if show_all:
            q += "&all=1"
        return self.get_json(q)

    def prune_pieces(
        self,
        btih: str,
        *,
        pieces: str | None = None,
        max_bytes: int | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, str] = {"hash": btih.lower()}
        if pieces is not None:
            params["pieces"] = pieces
        if max_bytes is not None:
            params["max_bytes"] = str(max_bytes)
        if force:
            params["force"] = "1"
        raw = self.post_form("/api/v2/torrents/prunePieces", params, timeout=120)
        return json.loads(raw.decode("utf-8"))

    def set_downloads_paused(self, paused: bool) -> dict[str, Any]:
        raw = self.post_form(
            "/api/v2/transfer/setDownloadsPaused",
            {"paused": "true" if paused else "false"},
        )
        return json.loads(raw.decode("utf-8"))

    def get_downloads_paused(self) -> bool:
        return bool(self.get_json("/api/v2/transfer/downloadsPaused").get("downloads_paused"))

    def set_force_start(self, btih: str, enabled: bool) -> None:
        self.post_form(
            "/api/v2/torrents/setForceStart",
            {"hashes": btih.lower(), "value": "true" if enabled else "false"},
        )

    def start_torrent(self, btih: str) -> None:
        self.post_form("/api/v2/torrents/start", {"hashes": btih.lower()})

    def delete_torrent(self, btih: str, delete_files: bool = True) -> None:
        self.post_form(
            "/api/v2/torrents/delete",
            {
                "hashes": btih.lower(),
                "deleteFiles": "true" if delete_files else "false",
            },
        )

    def add_torrent_file(
        self,
        torrent_bytes: bytes,
        filename: str,
        *,
        wanted_pieces: str,
        forced: bool = True,
        category: str | None = None,
        save_path: str | None = None,
    ) -> dict[str, Any]:
        fields = [
            ("paused", "false"),
            ("forced", "true" if forced else "false"),
            ("wanted_pieces", wanted_pieces),
        ]
        cat = category if category is not None else self.config.category
        if cat:
            fields.append(("category", cat))
        sp = save_path if save_path is not None else self.config.save_path
        if sp:
            fields.append(("savepath", sp))
            fields.append(("autoTMM", "false"))
        body, ctype = _build_multipart(
            fields,
            [("torrents", filename, torrent_bytes, "application/x-bittorrent")],
        )
        raw = self._request(
            "POST",
            "/api/v2/torrents/add",
            data=body,
            headers={"Content-Type": ctype},
            timeout=60,
        )
        return json.loads(raw.decode("utf-8"))

    def add_magnet(
        self,
        magnet: str,
        *,
        wanted_pieces: str = "none",
        forced: bool = True,
        category: str | None = None,
        save_path: str | None = None,
    ) -> dict[str, Any]:
        params = {
            "urls": magnet,
            "paused": "false",
            "forced": "true" if forced else "false",
            "wanted_pieces": wanted_pieces,
        }
        cat = category if category is not None else self.config.category
        if cat:
            params["category"] = cat
        sp = save_path if save_path is not None else self.config.save_path
        if sp:
            params["savepath"] = sp
            params["autoTMM"] = "false"
        raw = self.post_form("/api/v2/torrents/add", params, timeout=30)
        return json.loads(raw.decode("utf-8"))

    def export_torrent(self, btih: str) -> bytes:
        return self._request(
            "GET", f"/api/v2/torrents/export?hash={btih.lower()}", timeout=30
        )

    def stream_piece_data(
        self, btih: str, offset: int, length: int, dest_path: Path
    ) -> Path:
        """Stream `[offset, offset + length)` from rust-qbit into `dest_path`."""
        remaining = length
        cur = offset
        with dest_path.open("wb") as out:
            while remaining > 0:
                chunk_len = min(remaining, CHUNK_SIZE)
                chunk = self._request(
                    "GET",
                    f"/api/v2/torrents/pieceData?hash={btih.lower()}&offset={cur}&length={chunk_len}",
                    timeout=120,
                )
                if len(chunk) != chunk_len:
                    raise ValueError(
                        f"Short pieceData read: got {len(chunk)}, expected {chunk_len}"
                    )
                out.write(chunk)
                cur += chunk_len
                remaining -= chunk_len
        return dest_path

    def fetch_manifest(self, btih: str, dest: Path, timeout: int = 90) -> Path:
        """Retrieve a verified `.torrent` manifest via local BT_backup or rust-qbit BEP 9."""
        btih = btih.lower()
        if self.config.bt_backup_dir:
            local_tor = Path(self.config.bt_backup_dir) / f"{btih}.torrent"
            if local_tor.is_file():
                raw = local_tor.read_bytes()
                parse_torrent_bytes(raw, expected_btih=btih)
                dest.write_bytes(raw)
                return dest

        existed = self.get_torrent(btih) is not None
        if not existed:
            self.add_magnet(f"magnet:?xt=urn:btih:{btih}", wanted_pieces="none", forced=True)
        else:
            info = self.get_torrent(btih)
            if info and not info.get("has_metadata"):
                self.set_force_start(btih, True)

        deadline = time.monotonic() + timeout
        try:
            while time.monotonic() < deadline:
                info = self.get_torrent(btih)
                if info and info.get("has_metadata"):
                    raw = self.export_torrent(btih)
                    parse_torrent_bytes(raw, expected_btih=btih)
                    dest.write_bytes(raw)
                    return dest
                time.sleep(1.0)
            raise TimeoutError(f"Timed out waiting for torrent metadata {btih}")
        finally:
            if not existed:
                try:
                    self.delete_torrent(btih, delete_files=True)
                except Exception:
                    pass

    def fetch_byte_range(
        self,
        torrent_path: Path | None,
        btih: str,
        offset: int,
        length: int,
        dest_path: Path,
        *,
        timeout: int = 600,
        keep_seeding: bool | None = None,
    ) -> Path:
        """Download ONLY the pieces overlapping `[offset, offset + length)` and write bytes to `dest_path`."""
        btih = btih.lower()
        keep = self.config.keep_seeding if keep_seeding is None else keep_seeding

        first_p: int
        last_p: int
        if torrent_path is not None:
            manifest = parse_torrent_file(torrent_path, expected_btih=btih)
            first_p, last_p = manifest.piece_range_for_bytes(offset, length)
        else:
            info = self.get_piece_prio_compact(btih)
            pl = int(info["piece_length"])
            if pl <= 0:
                raise ValueError("Torrent metadata not available in rust-qbit")
            first_p = offset // pl
            last_p = (offset + length - 1) // pl

        piece_spec = f"{first_p}-{last_p}" if first_p != last_p else str(first_p)
        # Always persist Swarmholler-requested pieces as pinned (highest priority = 7)
        try:
            record_pinned_pieces(btih, first_p, last_p, reason="swarmholler")
        except Exception:
            pass

        existing = self.get_torrent(btih)
        added_here = False
        prev_forced = bool(existing.get("force_start")) if existing else False

        try:
            if existing is None:
                if torrent_path is None:
                    raise ValueError(
                        f"Torrent {btih} is not in rust-qbit and no .torrent manifest was supplied"
                    )
                self.add_torrent_file(
                    torrent_path.read_bytes(),
                    torrent_path.name,
                    wanted_pieces=piece_spec,
                    forced=True,
                )
                self.set_piece_prio(
                    btih, pieces=piece_spec, priority=7, exclusive=False
                )
                added_here = True
            else:
                # Elevate requested pieces to highest priority (7) even if already downloaded
                self.set_piece_prio(
                    btih, pieces=piece_spec, priority=7, exclusive=False
                )
                compact = self.get_piece_prio_compact(btih)
                if is_piece_range_covered(compact.get("have_ranges", []), first_p, last_p):
                    return self.stream_piece_data(btih, offset, length, dest_path)
                if existing.get("state", "").startswith("stopped"):
                    self.start_torrent(btih)
                if not prev_forced:
                    self.set_force_start(btih, True)

            deadline = time.monotonic() + timeout
            while True:
                compact = self.get_piece_prio_compact(btih)
                if is_piece_range_covered(compact.get("have_ranges", []), first_p, last_p):
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Timed out waiting for pieces {piece_spec} of {btih} "
                        f"(have {compact.get('have_wanted_count')}/{compact.get('wanted_count')} wanted)"
                    )
                time.sleep(1.0)

            return self.stream_piece_data(btih, offset, length, dest_path)
        finally:
            if added_here and not keep:
                try:
                    self.delete_torrent(btih, delete_files=True)
                except Exception:
                    pass
            elif not added_here and not prev_forced:
                try:
                    self.set_force_start(btih, False)
                except Exception:
                    pass


def get_client() -> QBitClient:
    cfg = QBitConfig.from_env()
    if cfg is None:
        raise ValueError(
            "SWARMHOLLER_QBIT_URL is not configured (set env var or swarmholler.local.json)"
        )
    return QBitClient(cfg)
