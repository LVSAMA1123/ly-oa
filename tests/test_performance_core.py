"""性能与核心算法修复的单元测试。"""
from __future__ import annotations

import random
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from src.excel_io import find_duplicate_rows
from src.locate import extract_fields
from src.ocr import EngineCache
from src.preprocess import normalize_size


def _brute_duplicates(fields_all):
    """原始 O(n^2) 语义，用于对照验证。"""
    dup = set()
    for i in range(len(fields_all)):
        for j in range(i + 1, len(fields_all)):
            same = sum(
                1 for a, b in zip(fields_all[i], fields_all[j])
                if a is not None and b is not None and str(a) != "" and a == b
            )
            if same >= 3:
                dup.add(i)
                dup.add(j)
    return dup


class TestDuplicateRows(unittest.TestCase):
    def test_matches_brute_force_random(self):
        rng = random.Random(20261228)
        pool = [None, "", "京A12345", 20.5, 45.0, 25.0, "08:30:00"]
        for _ in range(40):
            rows = [[rng.choice(pool) for _ in range(5)] for _ in range(30)]
            self.assertEqual(find_duplicate_rows(rows), _brute_duplicates(rows))

    def test_empty_and_partial_fields_not_duplicates(self):
        rows = [
            ("", "", "", 1.0, 2.0),
            ("", "", "", 1.0, 2.0),  # 仅 2 个非空字段相同
            (None, None, None, None, None),
            (None, None, None, None, None),
        ]
        self.assertEqual(find_duplicate_rows(rows), set())

    def test_three_matching_fields_triggers(self):
        rows = [
            ("京A1", "08:00", 20.0, 45.0, 25.0),
            ("京A1", "08:00", 20.0, 46.0, 26.0),  # 3 个相同
            ("京A2", "09:00", 21.0, 46.0, 25.0),  # 与前两行均不满足 3 个
        ]
        self.assertEqual(find_duplicate_rows(rows), {0, 1})

    def test_large_batch_is_fast(self):
        rows = [(f"京A{i % 300}", f"0{i % 10}:00", 20.0 + i % 5, 45.0, 25.0)
                for i in range(1000)]
        t0 = time.monotonic()
        result = find_duplicate_rows(rows)
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertTrue(result)


class TestEngineCache(unittest.TestCase):
    def test_concurrent_first_call_creates_single_engine(self):
        calls = []
        cache = EngineCache(factory=lambda k: (calls.append(k), object())[1], maxsize=2)
        results = []
        barrier = threading.Barrier(8)

        def worker():
            barrier.wait()
            results.append(cache.get(0.5))

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(set(map(id, results))), 1)

    def test_lru_eviction_and_rounding(self):
        created = []
        def factory(k):
            created.append(k)
            return object()

        cache = EngineCache(factory=factory, maxsize=2)
        a = cache.get(0.5001)
        b = cache.get(0.3)
        cache.get(0.5)       # 命中并刷新 a
        cache.get(0.7)       # 逐出 b
        self.assertEqual(len(cache), 2)
        self.assertIs(cache.get(0.5), a)
        self.assertNotIn(0.3, created[2:])
        self.assertEqual(created, [0.5, 0.3, 0.7])
        self.assertIsNotNone(b)


class TestPreprocessBounds(unittest.TestCase):
    def test_tiny_image_upscale_capped(self):
        img = np.zeros((2, 2, 3), dtype=np.uint8)
        out = normalize_size(img)
        self.assertLessEqual(max(out.shape[:2]), 6)
        self.assertGreaterEqual(min(out.shape[:2]), 2)

    def test_extreme_aspect_long_side_capped(self):
        img = np.zeros((100, 10000, 3), dtype=np.uint8)
        out = normalize_size(img)
        self.assertLessEqual(max(out.shape[:2]), 4096)
        self.assertEqual(out.shape[2], 3)

    def test_normal_image_unchanged_scale(self):
        img = np.zeros((1200, 1600, 3), dtype=np.uint8)
        out = normalize_size(img)
        self.assertEqual(out.shape, img.shape)


class TestLocateNorm(unittest.TestCase):
    def test_extract_fields_with_precomputed_norm(self):
        # box 四点、文本、置信度
        result = [
            ([[10, 10], [60, 10], [60, 30], [10, 30]], "毛重: 45.60", 0.95),
            ([[80, 10], [140, 10], [140, 30], [80, 30]], "12.34", 0.91),
            ([[160, 10], [210, 10], [210, 30], [160, 30]], "发货：", 0.9),
        ]
        engine = mock.Mock(return_value=(result, 0.1))
        with mock.patch("src.locate.get_engine", return_value=engine):
            out = extract_fields(np.zeros((40, 240, 3), dtype=np.uint8))
        self.assertIn("毛重", out)
        self.assertIn("45.60", out["毛重"][0])


if __name__ == "__main__":
    unittest.main()
