"""第四轮优化的单元测试：内容哈希、CPU 自适应并发与 workers 截断提示。"""
from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src.config import Config
from src.gui_helpers import file_sha256, same_photo_content
from src.main import _n_workers
from src.ocr import recommended_workers


class TestFileSha256(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_same_content_different_paths_share_digest(self):
        a = self.root / "a.jpg"
        b = self.root / "2026年11月2日" / "b.jpg"
        b.parent.mkdir()
        a.write_bytes(b"same-bytes")
        shutil.move(str(a), str(b))
        self.assertEqual(file_sha256(b), file_sha256(b))
        copied = self.root / "copy.jpg"
        shutil.copy2(b, copied)
        self.assertEqual(file_sha256(b), file_sha256(copied))
        self.assertTrue(same_photo_content(b, copied))

    def test_different_content_different_digest(self):
        a = self.root / "a.jpg"
        b = self.root / "b.jpg"
        a.write_bytes(b"content-A")
        b.write_bytes(b"content-B")
        self.assertNotEqual(file_sha256(a), file_sha256(b))

    def test_missing_file_returns_none(self):
        self.assertIsNone(file_sha256(self.root / "missing.jpg"))

    def test_large_file_chunked(self):
        p = self.root / "big.bin"
        p.write_bytes(b"x" * (1 << 21) + b"y")
        d = file_sha256(p, chunk_size=1 << 18)
        self.assertEqual(len(d), 64)
        self.assertEqual(d, file_sha256(p, chunk_size=1 << 20))


class TestRecommendedWorkers(unittest.TestCase):
    def test_default_capped_by_cpu(self):
        with mock.patch("src.ocr.os.cpu_count", return_value=4):
            self.assertEqual(recommended_workers(), 4)
        with mock.patch("src.ocr.os.cpu_count", return_value=16):
            self.assertEqual(recommended_workers(), 8)

    def test_configured_value_capped_by_cpu(self):
        with mock.patch("src.ocr.os.cpu_count", return_value=3):
            self.assertEqual(recommended_workers(8), 3)
            self.assertEqual(recommended_workers(2), 2)
            self.assertEqual(recommended_workers(0), 1)
            self.assertEqual(recommended_workers(-5), 1)

    def test_n_workers_logs_when_truncated(self):
        cfg = Config(
            日报_dir=None, reference_xlsx=None, template_path=None,
            log_dir=Path("logs"), log_file=Path("logs/run.log"),
            input_roots=[], confidence_threshold=0.85,
            default_driver_name="", workers=8,
        )
        with mock.patch("src.main.os.cpu_count", return_value=2), \
             mock.patch("src.main.log_error") as spy:
            self.assertEqual(_n_workers(cfg), 2)
        spy.assert_called_once()
        self.assertIn("workers=8", spy.call_args[0][1])
        self.assertIn("CPU 核数 2", spy.call_args[0][1])
        self.assertIn("实际使用 2", spy.call_args[0][1])

    def test_n_workers_no_warning_when_within_cpu(self):
        cfg = Config(
            日报_dir=None, reference_xlsx=None, template_path=None,
            log_dir=Path("logs"), log_file=Path("logs/run.log"),
            input_roots=[], confidence_threshold=0.85,
            default_driver_name="", workers=4,
        )
        with mock.patch("src.main.os.cpu_count", return_value=8), \
             mock.patch("src.main.log_error") as spy:
            self.assertEqual(_n_workers(cfg), 4)
        spy.assert_not_called()


if __name__ == "__main__":
    unittest.main()
