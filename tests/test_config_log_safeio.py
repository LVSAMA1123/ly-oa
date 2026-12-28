"""配置校验、日志轮转与本地安全边界修复的单元测试。"""
from __future__ import annotations

import configparser
import logging
import tempfile
import unittest
from pathlib import Path

from src.config import Config, validate_ocr_params
from src.log import MAX_LOG_BYTES, _ensure_logger, append_crash_log, short_traceback
from src.safe_io import (
    atomic_write_text, schtasks_tr, validate_task_exe,
)


class TestConfigValidation(unittest.TestCase):
    def test_validate_ocr_params_ok(self):
        self.assertEqual(validate_ocr_params("0.85", "8"), (0.85, 8))
        self.assertEqual(validate_ocr_params(0, 1), (0.0, 1))

    def test_validate_ocr_params_rejects_bad_values(self):
        for conf, workers in [("abc", "8"), ("1.5", "8"), ("-0.1", "8"),
                              ("0.85", "0"), ("0.85", "99"), ("0.85", "x")]:
            with self.subTest(conf=conf, workers=workers):
                with self.assertRaises(ValueError):
                    validate_ocr_params(conf, workers)

    def test_config_load_rejects_bad_ocr_settings(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tpl = root / "tpl.xlsx"
            tpl.write_bytes(b"x")
            cfg_ini = root / "config.ini"
            cfg_ini.write_text(
                "[paths]\nreference_xlsx = tpl.xlsx\ntemplate = t.json\n"
                "log_dir = logs\ninput_roots = .\n"
                "[ocr]\nconfidence_threshold = 3.0\nworkers = 8\n",
                encoding="utf-8")
            with self.assertRaises(ValueError):
                Config.load(cfg_ini)


class TestLogRotation(unittest.TestCase):
    def tearDown(self):
        # Windows 上关闭测试产生的 FileHandler，避免占用临时目录
        for name in list(logging.root.manager.loggerDict):
            if not name.startswith("lyoa_"):
                continue
            logger = logging.getLogger(name)
            for h in list(logger.handlers):
                h.close()
                logger.removeHandler(h)

    def test_ensure_logger_uses_rotation(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "run.log"
            logger = _ensure_logger(p)
            try:
                self.assertTrue(any(isinstance(h, logging.handlers.RotatingFileHandler)
                                    for h in logger.handlers))
                self.assertEqual(logger.handlers[0].maxBytes, MAX_LOG_BYTES)
            finally:
                for h in list(logger.handlers):
                    h.close()
                    logger.removeHandler(h)

    def test_short_traceback_limits_lines_and_scrubs_paths(self):
        base = Path("C:/Users/liu/app")
        text = "\n".join(f"line {i} {base / 'src' / 'ocr.py'}" for i in range(30))
        short = short_traceback(text, max_lines=5, base=base)
        self.assertEqual(len(short.splitlines()), 5)
        self.assertNotIn("C:\\Users\\liu", short)
        self.assertNotIn(str(base), short)

    def test_append_crash_log_rotates(self):
        with tempfile.TemporaryDirectory() as td:
            err = Path(td) / "errors.log"
            append_crash_log(err, "A" * 60, max_bytes=100, backup_count=2)
            append_crash_log(err, "B" * 60, max_bytes=100, backup_count=2)
            append_crash_log(err, "C" * 60, max_bytes=100, backup_count=2)
            self.assertTrue(err.exists())
            self.assertTrue(err.with_name("errors.log.1").exists())
            self.assertIn("C", err.read_text(encoding="utf-8"))


class TestSafeIOExtras(unittest.TestCase):
    def test_atomic_write_text_replaces_and_preserves_on_error(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "config.ini"
            atomic_write_text(p, "v1")
            self.assertEqual(p.read_text(encoding="utf-8"), "v1")
            atomic_write_text(p, "v2", backup=True)
            self.assertEqual(p.read_text(encoding="utf-8"), "v2")
            self.assertEqual(p.with_name("config.ini.bak").read_text(encoding="utf-8"), "v1")
            self.assertFalse(list(Path(td).glob(".*.tmp")))

    def test_atomic_write_text_keeps_original_when_target_is_dir(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "folder"
            d.mkdir()
            sentinel = d / "keep.txt"
            sentinel.write_text("keep", encoding="utf-8")
            with self.assertRaises(OSError):
                atomic_write_text(d, "x")
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")
            self.assertFalse(list(Path(td).glob(".folder_*.tmp")))

    def test_task_exe_whitelist_and_schtasks_tr(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            exe = root / "ly-oa.exe"
            exe.write_bytes(b"MZ")
            self.assertEqual(validate_task_exe(exe, root), exe.resolve())
            self.assertEqual(schtasks_tr(exe), f'"{exe}" --auto')

            evil = root / "calc.exe"
            evil.write_bytes(b"MZ")
            with self.assertRaises(ValueError):
                validate_task_exe(evil, root)

            with self.assertRaises(ValueError):
                validate_task_exe(root / "ly-oa%PATH%.exe", root)
            with self.assertRaises(ValueError):
                schtasks_tr(root / 'a&b.exe')
            with self.assertRaises(ValueError):
                schtasks_tr(exe, ("--auto", "--evil"))

    def test_config_text_serialization(self):
        cp = configparser.ConfigParser()
        cp["ocr"] = {"workers": "4"}
        from src.safe_io import config_text
        self.assertIn("workers = 4", config_text(cp))


if __name__ == "__main__":
    unittest.main()
