"""src.safe_io 单元测试：Excel 公式注入与本地路径白名单。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.safe_io import (
    MAX_CELL_CHARS,
    is_safe_local_file,
    safe_cell_value,
    safe_hyperlink_path,
    validate_output_path,
)


class SafeCellValueTest(unittest.TestCase):
    def test_formula_starters_are_escaped(self):
        for payload in (
            "=HYPERLINK(\"http://evil\",\"click\")",
            "+cmd|'/C calc'!A0",
            "-1+1",
            "@SUM(1+1)*cmd|'/C calc'!A0",
            "\t=1+1",
            "\r=1+1",
            "  =WEBSERVICE(\"http://evil\")",
        ):
            with self.subTest(payload=payload):
                out = safe_cell_value(payload)
                self.assertEqual(out, "'" + payload)

    def test_normal_values_unchanged(self):
        for value in ("石膏废渣", "蒙A12345D", "XMG20260812093412", "", None, 42,
                      3.14, date(2026, 8, 12), datetime(2026, 8, 12, 9, 34, 12)):
            with self.subTest(value=value):
                self.assertEqual(safe_cell_value(value), value)

    def test_illegal_chars_and_length(self):
        self.assertEqual(safe_cell_value("a\x00b\x0bc"), "abc")
        long_text = "A" * (MAX_CELL_CHARS + 100)
        self.assertEqual(len(safe_cell_value(long_text)), MAX_CELL_CHARS)
        self.assertEqual(safe_cell_value("=" + long_text),
                         "'" + "=" + long_text[:MAX_CELL_CHARS - 1])


class LocalPathTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.allowed = self.root / "allowed"
        self.allowed.mkdir()
        self.outside = self.root / "outside"
        self.outside.mkdir()
        self.good = self.allowed / "photo.jpg"
        self.good.write_bytes(b"fake-jpeg")
        self.bad = self.outside / "secret.txt"
        self.bad.write_bytes(b"secret")

    def tearDown(self):
        self.tmp.cleanup()

    def test_local_file_inside_root(self):
        self.assertTrue(is_safe_local_file(self.good, allowed_roots=[self.allowed]))
        self.assertEqual(safe_hyperlink_path(self.good, [self.allowed]), str(self.good))
        self.assertEqual(validate_output_path(self.good, [self.allowed],
                                              allowed_suffixes=(".jpg",)), self.good)

    def test_rejects_outside_root_and_wrong_suffix(self):
        self.assertFalse(is_safe_local_file(self.bad, allowed_roots=[self.allowed]))
        self.assertIsNone(safe_hyperlink_path(self.bad, [self.allowed]))
        self.assertFalse(is_safe_local_file(self.good, allowed_suffixes=(".xlsx",)))
        with self.assertRaises(ValueError):
            validate_output_path(self.bad, [self.allowed])

    def test_rejects_unc_relative_and_missing(self):
        for p in (r"\\server\share\photo.jpg", "//server/share/photo.jpg",
                  "relative/photo.jpg", self.allowed / "missing.xlsx", None):
            with self.subTest(path=p):
                self.assertFalse(is_safe_local_file(p))
                self.assertIsNone(safe_hyperlink_path(p))


if __name__ == "__main__":
    unittest.main()
