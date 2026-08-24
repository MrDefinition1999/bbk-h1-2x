#!/usr/bin/env python3
"""Unit tests for the compiler-free V1 game wrapper specialization."""

from __future__ import annotations

import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from install_h1_v2_v1_game_suite import (
    OLD_CACHE_SEQUENCE,
    OLD_EXTERNAL_PATH,
    OLD_SIZE_SEQUENCE,
    cache_sequence,
    patch_external_payload,
    size_sequence,
)


class GameSuiteWrapperTests(unittest.TestCase):
    def test_patches_path_size_and_cache_end_once(self) -> None:
        template = b"a" + OLD_EXTERNAL_PATH + b"b" + OLD_SIZE_SEQUENCE + b"c" + OLD_CACHE_SEQUENCE
        patched = patch_external_payload(template, r"A:\CHESS1.BIN", 0x12345)
        self.assertIn(b"A:\\CHESS1.BIN", patched)
        self.assertIn(size_sequence(0x12345), patched)
        self.assertIn(cache_sequence(0x12345), patched)
        self.assertNotIn(OLD_SIZE_SEQUENCE, patched)
        end_words = struct.unpack("<II", cache_sequence(0x12345))
        self.assertEqual(end_words, (0x3C0183C1, 0x34222370))

    def test_rejects_path_of_different_length(self) -> None:
        template = OLD_EXTERNAL_PATH + OLD_SIZE_SEQUENCE + OLD_CACHE_SEQUENCE
        with self.assertRaisesRegex(ValueError, "exactly 13"):
            patch_external_payload(template, r"A:\X.BIN", 1)

    def test_rejects_missing_compiled_sequence(self) -> None:
        with self.assertRaisesRegex(ValueError, "compiled game-size"):
            patch_external_payload(OLD_EXTERNAL_PATH + OLD_CACHE_SEQUENCE, r"A:\CHESS1.BIN", 1)


if __name__ == "__main__":
    unittest.main()
