"""memo_embed without a model: packing, nearest-neighbour search, and the off switch."""

import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ["MEMO_EMBED_ENABLED"] = "0"
os.environ.setdefault("MEMO_VAULT", tempfile.mkdtemp(prefix="memo-embed-test-"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import memo_embed  # noqa: E402


class EmbedTest(unittest.TestCase):
    def test_pack_sizes_and_signs(self):
        bits, i8 = memo_embed._pack([0.5, -0.25, 0.0, 1.0, -1.0, 0.1, 0.2, 0.3, 0.4])
        self.assertEqual(len(bits), 2)                    # 9 dimensions -> 2 bytes
        self.assertEqual(len(i8), 9)
        self.assertEqual(format(int.from_bytes(bits, "big"), "09b"), "100101111")
        self.assertEqual(i8[3], 127)
        self.assertEqual(i8[4], 129)                      # -127 as an unsigned byte

    def test_nearest_ranks_by_cosine_and_applies_floor_and_prior(self):
        vectors = {"a#0": [1.0, 0.0, 0.0, 0.0], "b#0": [0.9, 0.4, 0.0, 0.0], "c#0": [-1.0, 0.0, 0.0, 0.0]}
        packed = {ref: memo_embed._pack(v) for ref, v in vectors.items()}
        refs = list(packed)
        data = (refs, [int.from_bytes(packed[r][0], "big") for r in refs], [packed[r][1] for r in refs])
        original = memo_embed._load
        memo_embed._load = lambda kind: data
        try:
            near = memo_embed._nearest("section", [1.0, 0.0, 0.0, 0.0], 10, 0.5)
            self.assertEqual([ref for _score, ref in near], ["a#0", "b#0"])      # c is below the floor
            near = memo_embed._nearest("section", [1.0, 0.0, 0.0, 0.0], 10, 0.5,
                                       prior=lambda ref: 0.5 if ref == "a#0" else 1.0)
            self.assertEqual(near[0][1], "b#0")
        finally:
            memo_embed._load = original

    def test_switched_off_returns_nothing_and_starts_nothing(self):
        self.assertFalse(memo_embed.enabled())
        self.assertEqual(memo_embed.search("section", ["anything"]), [])
        self.assertEqual(memo_embed.index(), {"enabled": 0})
        memo_embed.kick()                                  # must not raise or spawn


if __name__ == "__main__":
    unittest.main()
