"""GUI 纯辅助函数修复的单元测试（不依赖 tkinter）。"""
from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path

from src.gui_helpers import (
    _BoundedCache, log_files_signature, parse_all_runs, same_photo_content,
)
from src.main import _is_fatal_ocr_error


class TestBoundedCache(unittest.TestCase):
    def test_lru_eviction(self):
        cache = _BoundedCache(maxsize=2)
        cache.store("a", 1)
        cache.store("b", 2)
        self.assertEqual(cache.lookup("a"), (1, True))
        cache.store("c", 3)
        self.assertEqual(cache.lookup("b"), (None, False))
        self.assertEqual(cache.lookup("a"), (1, True))
        self.assertEqual(len(cache), 2)


class TestRunLogCache(unittest.TestCase):
    def test_parse_all_runs_and_signature(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "ly-oa_20261227.log"
            f.write_text(
                "[RUN] mode=auto date=2026-12-27 ok=10 fail=0 yellow=1 status=完成\n"
                "[RUN] mode=auto date=2026-12-27 ok=12 fail=0 yellow=0 status=完成\n"
                "[RUN] mode=day date=2026-12-26 ok=8 fail=1 yellow=0 status=完成\n",
                encoding="utf-8")
            sig1 = log_files_signature([f])
            runs = parse_all_runs([f])
            self.assertEqual(len(runs), 2)
            self.assertEqual(runs[0]["ok"], "12")
            self.assertEqual(runs[1]["ok"], "8")
            f.write_text(f.read_text(encoding="utf-8") + "[IMG] extra\n", encoding="utf-8")
            self.assertNotEqual(sig1, log_files_signature([f]))

    def test_bounded_cache_evicts_old_entries(self):
        cache = _BoundedCache(maxsize=8)
        for i in range(20):
            cache.store(("k", i), [date(2026, 12, 28)])
        self.assertEqual(len(cache), 8)
        self.assertEqual(cache.lookup(("k", 0)), (None, False))


class TestSamePhotoContent(unittest.TestCase):
    def test_detects_same_size_different_content(self):
        with tempfile.TemporaryDirectory() as td:
            a, b = Path(td) / "a.jpg", Path(td) / "b.jpg"
            a.write_bytes(b"AAAABBBB")
            b.write_bytes(b"AAAACCCC")
            self.assertEqual(a.stat().st_size, b.stat().st_size)
            self.assertFalse(same_photo_content(a, b))
            self.assertTrue(same_photo_content(a, a))
            b.write_bytes(a.read_bytes())
            self.assertTrue(same_photo_content(a, b))
            self.assertFalse(same_photo_content(a, Path(td) / "missing.jpg"))


class TestFatalOcrError(unittest.TestCase):
    def test_classifies_environment_errors(self):
        self.assertTrue(_is_fatal_ocr_error(ImportError("no module named rapidocr")))
        self.assertTrue(_is_fatal_ocr_error(FileNotFoundError("model.onnx missing")))
        self.assertTrue(_is_fatal_ocr_error(RuntimeError("onnxruntime DLL load failed")))
        self.assertFalse(_is_fatal_ocr_error(ValueError("bad crop")))


if __name__ == "__main__":
    unittest.main()
