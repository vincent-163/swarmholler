"""Unit tests for pure-Python bencode parser and rust-qbit backend helpers."""

import hashlib
import unittest

from bencode_torrent import parse_torrent_bytes
from qbit_backend import is_piece_range_covered
import aa_maintainer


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

    def test_maintainer_priority_rules(self):
        # 10 pieces:
        #   0-1: 0 peers -> Normal (4)
        #   2-3: 1 peer  -> Low (1)
        #   4-7: 2 peers -> Skip (0)
        #   8-9: 3 peers -> Skip (0)
        #   piece 5 is Swarmholler-pinned -> Highest (7)!
        snaps = {
            "p1": aa_maintainer.PeerSnapshot([[2, 9]], 100.0),
            "p2": aa_maintainer.PeerSnapshot([[4, 9]], 100.0),
            "p3": aa_maintainer.PeerSnapshot([[8, 9]], 100.0),
        }
        counts = aa_maintainer.expand_ranges_to_counts(snaps, 10)
        self.assertEqual(counts, [0, 0, 1, 1, 2, 2, 2, 2, 3, 3])
        rle = aa_maintainer.compute_desired_prio_rle(
            10, counts, pinned={5}, has_peer_observations=True, tracker_seeds=3
        )
        self.assertEqual(
            rle,
            [
                [0, 1, 4],  # 0 peers -> Normal
                [2, 3, 1],  # 1 peer  -> Low
                [4, 4, 0],  # 2 peers -> Skip
                [5, 5, 7],  # Swarmholler pinned -> Highest
                [6, 9, 0],  # 2-3 peers -> Skip
            ],
        )

    def test_maintainer_gc_requires_3_peers_and_orders_by_uploads(self):
        class FakeClient:
            def __init__(self):
                self.pruned = []

            def get_piece_uploads(self, btih, prunable=False):
                # Pieces 4 (2 peers, 10 uploads), 5 (pinned, 3 peers, 99 uploads),
                # 8 (3 peers, 1 upload), 9 (3 peers, 5 uploads)
                return {
                    "pieces": [
                        {"index": 4, "have": True, "prio": 0, "upload_count": 10.0, "uploaded_bytes": 1000, "piece_len": 100},
                        {"index": 5, "have": True, "prio": 0, "upload_count": 99.0, "uploaded_bytes": 9900, "piece_len": 100},
                        {"index": 8, "have": True, "prio": 0, "upload_count": 1.0, "uploaded_bytes": 100, "piece_len": 100},
                        {"index": 9, "have": True, "prio": 0, "upload_count": 5.0, "uploaded_bytes": 500, "piece_len": 100},
                    ]
                }

            def get_peer_pieces(self, btih, fmt="ranges"):
                return {
                    "num_pieces": 10,
                    "peers": {
                        "1.1.1.1:1": {"have_ranges": [[4, 9]]},
                        "2.2.2.2:1": {"have_ranges": [[4, 9]]},
                        "3.3.3.3:1": {"have_ranges": [[5, 5], [8, 9]]},
                    },
                }

            def prune_pieces(self, btih, pieces=None):
                self.pruned.append((btih, pieces))
                return {"pruned_pieces": 2, "reclaimed_bytes": 200}

        fc = FakeClient()
        m = aa_maintainer.AnnaMaintainer(
            fc,
            categories={"anna-all"},
            disk_path="/",
            gc_threshold_tib=70.0,
            gc_target_tib=69.0,
            pause_threshold_tib=100.0,
            resume_threshold_tib=99.0,
            gc_min_peers=3,
            peer_ttl_sec=600.0,
        )
        pruned, reclaimed, eligible = m._run_gc(
            [{"hash": "a" * 40, "has_metadata": True, "category": "anna-all"}],
            pins_by_hash={"a" * 40: {5}},
            target_reclaim_bytes=500,
            now=100.0,
        )
        # Only pieces 8 and 9 are eligible (piece 4 has only 2 peers; piece 5 is pinned!)
        self.assertEqual(eligible, 2)
        self.assertEqual(pruned, 2)
        self.assertEqual(reclaimed, 200)
        self.assertEqual(fc.pruned, [("a" * 40, "8-9")])


if __name__ == "__main__":
    unittest.main()
