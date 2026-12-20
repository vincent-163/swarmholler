"""Unit tests for pure-Python bencode parser and rust-qbit backend helpers."""

import hashlib
import unittest

from bencode_torrent import parse_torrent_bytes
from qbit_backend import is_piece_range_covered


def _bencode(v) -> bytes:
    if isinstance(v, int):
        return f"i{v}e".encode()
    if isinstance(v, bytes):
        return f"{len(v)}:".encode() + v
    if isinstance(v, str):
        b = v.encode()
        return f"{len(b)}:".encode() + b
    if isinstance(v, list):
        return b"l" + b"".join(_bencode(x) for x in v) + b"e"
    if isinstance(v, dict):
        items = sorted(
            ((k.encode() if isinstance(k, str) else k, val) for k, val in v.items()),
            key=lambda kv: kv[0],
        )
        return b"d" + b"".join(_bencode(k) + _bencode(val) for k, val in items) + b"e"
    raise TypeError(type(v))


class TestBencodeAndQBit(unittest.TestCase):
    def test_multi_file_manifest_and_piece_ranges(self):
        info = {
            b"name": b"books_pack",
            b"piece length": 1024,
            b"pieces": b"\x00" * (20 * 4),  # 4 pieces
            b"files": [
                {b"length": 1500, b"path": [b"0123456789abcdef0123456789abcdef.epub"]},
                {b"length": 2000, b"path": [b"sub", b"fedcba9876543210fedcba9876543210.pdf"]},
            ],
        }
        info_raw = _bencode(info)
        expected_btih = hashlib.sha1(info_raw).hexdigest()
        torrent_raw = b"d8:announce15:http://test/ann4:info" + info_raw + b"e"

        m = parse_torrent_bytes(torrent_raw, expected_btih=expected_btih)
        self.assertEqual(m.btih, expected_btih)
        self.assertEqual(m.num_pieces, 4)
        self.assertEqual(m.total_size, 3500)
        self.assertEqual(len(m.files), 2)

        f1 = m.file_by_index(1)
        self.assertEqual((f1.offset, f1.length, f1.first_piece, f1.last_piece), (0, 1500, 0, 1))
        f2 = m.file_by_index(2)
        self.assertEqual((f2.offset, f2.length, f2.first_piece, f2.last_piece), (1500, 2000, 1, 3))

        self.assertEqual(m.piece_range_for_bytes(1024, 1024), (1, 1))
        self.assertEqual(m.piece_range_for_bytes(1023, 2), (0, 1))

        with self.assertRaises(ValueError):
            parse_torrent_bytes(torrent_raw, expected_btih="0" * 40)

    def test_piece_range_coverage(self):
        self.assertTrue(is_piece_range_covered([[0, 5], [6, 10]], 2, 8))
        self.assertFalse(is_piece_range_covered([[0, 4], [6, 10]], 2, 8))
        self.assertTrue(is_piece_range_covered([[3, 3]], 3, 3))
        self.assertFalse(is_piece_range_covered([], 0, 0))


if __name__ == "__main__":
    unittest.main()
