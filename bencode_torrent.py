"""Pure-Python bencode & .torrent manifest parser with piece-range calculation.

Replaces external `aria2c --show-files=true` calls for manifest verification,
file indexing, and byte-offset -> piece-range mapping for piece-selective
BitTorrent clients such as rust-qbit.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class BencodeError(ValueError):
    """Raised when bencoded input is malformed."""


def _decode_at(buf: bytes | memoryview, pos: int) -> tuple[Any, int]:
    if pos >= len(buf):
        raise BencodeError("Unexpected EOF in bencode")
    ch = buf[pos]
    if ch == ord("i"):
        end = buf.index(b"e", pos + 1) if isinstance(buf, bytes) else bytes(buf).index(b"e", pos + 1)
        return int(bytes(buf[pos + 1 : end])), end + 1
    if ch == ord("l"):
        pos += 1
        out = []
        while pos < len(buf) and buf[pos] != ord("e"):
            val, pos = _decode_at(buf, pos)
            out.append(val)
        if pos >= len(buf):
            raise BencodeError("Unterminated list")
        return out, pos + 1
    if ch == ord("d"):
        pos += 1
        out: dict[bytes, Any] = {}
        while pos < len(buf) and buf[pos] != ord("e"):
            key, pos = _decode_at(buf, pos)
            if not isinstance(key, bytes):
                raise BencodeError("Dict key must be bytes")
            val, pos = _decode_at(buf, pos)
            out[key] = val
        if pos >= len(buf):
            raise BencodeError("Unterminated dict")
        return out, pos + 1
    if ord("0") <= ch <= ord("9"):
        colon = bytes(buf).index(b":", pos)
        length = int(bytes(buf[pos:colon]))
        start = colon + 1
        end = start + length
        if end > len(buf):
            raise BencodeError("Byte string truncated")
        return bytes(buf[start:end]), end
    raise BencodeError(f"Invalid bencode token {ch!r} at offset {pos}")


def _skip_value(buf: bytes, pos: int) -> int:
    if pos >= len(buf):
        raise BencodeError("Unexpected EOF")
    ch = buf[pos]
    if ch == ord("i"):
        return buf.index(b"e", pos + 1) + 1
    if ch == ord("l"):
        pos += 1
        while buf[pos] != ord("e"):
            pos = _skip_value(buf, pos)
        return pos + 1
    if ch == ord("d"):
        pos += 1
        while buf[pos] != ord("e"):
            pos = _skip_value(buf, pos)
            pos = _skip_value(buf, pos)
        return pos + 1
    if ord("0") <= ch <= ord("9"):
        colon = buf.index(b":", pos)
        length = int(buf[pos:colon])
        end = colon + 1 + length
        if end > len(buf):
            raise BencodeError("Truncated byte string")
        return end
    raise BencodeError(f"Invalid bencode token at {pos}")


def extract_raw_info_bytes(raw: bytes) -> bytes:
    """Locate the exact raw bencoded `info` dictionary slice for SHA-1 infohash."""
    if not raw or raw[0] != ord("d"):
        raise BencodeError("Torrent root must be a bencoded dict")
    pos = 1
    while pos < len(raw) and raw[pos] != ord("e"):
        colon = raw.index(b":", pos)
        klen = int(raw[pos:colon])
        kstart = colon + 1
        kend = kstart + klen
        key = raw[kstart:kend]
        vstart = kend
        vend = _skip_value(raw, vstart)
        if key == b"info":
            return raw[vstart:vend]
        pos = vend
    raise BencodeError("Torrent missing 'info' dictionary")


@dataclass(frozen=True)
class TorrentFileEntry:
    index: int  # 1-based (matches aria2c --select-file order)
    path: str  # relative path including root folder for multi-file torrents
    offset: int  # global byte offset in torrent
    length: int
    first_piece: int
    last_piece: int


@dataclass(frozen=True)
class TorrentManifest:
    btih: str
    name: str
    piece_length: int
    num_pieces: int
    total_size: int
    is_multi_file: bool
    files: tuple[TorrentFileEntry, ...]

    def piece_range_for_bytes(self, offset: int, length: int) -> tuple[int, int]:
        if length <= 0:
            raise ValueError("Byte range length must be positive")
        if offset < 0 or offset + length > self.total_size:
            raise ValueError(
                f"Byte range [{offset}, {offset + length}) exceeds torrent size {self.total_size}"
            )
        first = offset // self.piece_length
        last = (offset + length - 1) // self.piece_length
        return int(first), min(int(last), self.num_pieces - 1)

    def file_by_index(self, index: int) -> TorrentFileEntry:
        if index < 1 or index > len(self.files):
            raise IndexError(f"File index {index} out of range 1..{len(self.files)}")
        return self.files[index - 1]

    def to_aria2_listing(self) -> bytes:
        """Render a listing compatible with aria2c --show-files=true parsers."""
        lines = [f"Info Hash: {self.btih}".encode()]
        for entry in self.files:
            lines.append(f"{entry.index:4d}|./{entry.path}".encode("utf-8", "surrogateescape"))
            lines.append(f"    |({entry.length:,})".encode("ascii"))
        return b"\n".join(lines) + b"\n"


def parse_torrent_bytes(raw: bytes, expected_btih: str | None = None) -> TorrentManifest:
    """Parse a `.torrent` file and optionally verify its v1 SHA-1 infohash."""
    info_raw = extract_raw_info_bytes(raw)
    btih = hashlib.sha1(info_raw).hexdigest().lower()
    if expected_btih is not None and btih != expected_btih.lower():
        raise ValueError(f"Torrent infohash mismatch: got {btih}, expected {expected_btih}")

    info, _ = _decode_at(info_raw, 0)
    if not isinstance(info, dict):
        raise BencodeError("Torrent 'info' must be a dict")

    piece_length = int(info[b"piece length"])
    if piece_length <= 0:
        raise BencodeError("Invalid piece length")
    pieces_raw = info.get(b"pieces", b"")
    if len(pieces_raw) % 20 != 0:
        raise BencodeError("Invalid pieces hash array length")
    num_pieces = len(pieces_raw) // 20

    name_bytes = info.get(b"name.utf-8") or info.get(b"name") or btih.encode()
    name = name_bytes.decode("utf-8", "replace")

    entries: list[TorrentFileEntry] = []
    offset = 0
    if b"files" in info:
        is_multi = True
        for idx, fdict in enumerate(info[b"files"], start=1):
            length = int(fdict[b"length"])
            parts_raw = fdict.get(b"path.utf-8") or fdict.get(b"path") or []
            rel_parts = [p.decode("utf-8", "replace") for p in parts_raw]
            rel_path = "/".join([name, *rel_parts]) if name else "/".join(rel_parts)
            if length > 0:
                first_p = offset // piece_length
                last_p = (offset + length - 1) // piece_length
            else:
                first_p = offset // piece_length if num_pieces > 0 else 0
                last_p = first_p
            entries.append(
                TorrentFileEntry(
                    index=idx,
                    path=rel_path,
                    offset=offset,
                    length=length,
                    first_piece=min(first_p, max(0, num_pieces - 1)),
                    last_piece=min(last_p, max(0, num_pieces - 1)),
                )
            )
            offset += length
        total_size = offset
    else:
        is_multi = False
        total_size = int(info[b"length"])
        first_p = 0
        last_p = (total_size - 1) // piece_length if total_size > 0 else 0
        entries.append(
            TorrentFileEntry(
                index=1,
                path=name,
                offset=0,
                length=total_size,
                first_piece=first_p,
                last_piece=min(last_p, max(0, num_pieces - 1)),
            )
        )

    if num_pieces == 0 and total_size > 0:
        num_pieces = (total_size + piece_length - 1) // piece_length

    return TorrentManifest(
        btih=btih,
        name=name,
        piece_length=piece_length,
        num_pieces=num_pieces,
        total_size=total_size,
        is_multi_file=is_multi,
        files=tuple(entries),
    )


def parse_torrent_file(path: Path | str, expected_btih: str | None = None) -> TorrentManifest:
    return parse_torrent_bytes(Path(path).read_bytes(), expected_btih=expected_btih)
