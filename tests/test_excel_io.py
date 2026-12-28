"""src.excel_io 单元测试：公式转义、超链接白名单、原子写与句柄关闭。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from openpyxl import Workbook, load_workbook

from src.excel_io import create_daily_xlsx
from src.validate import Record


def _make_template(path: Path) -> None:
    wb = Workbook()
    ws = wb.active
    ws.cell(row=1, column=1, value="示例车间A 石膏日报")
    ws.merge_cells("A1:J1")
    for c in range(1, 11):
        ws.cell(row=2, column=c, value=f"表头{c}")
    for r in range(3, 6):
        ws.cell(row=r, column=1, value=r - 2)
    ws.cell(row=6, column=1, value="合计")
    ws.merge_cells("B6:F6")
    ws.cell(row=6, column=7, value="=SUM(G3:G5)")
    ws.cell(row=6, column=8, value="=SUM(H3:H5)")
    ws.cell(row=6, column=9, value="=SUM(I3:I5)")
    wb.save(path)
    wb.close()


class CreateDailyXlsxTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.template = self.root / "template.xlsx"
        _make_template(self.template)
        self.out = self.root / "日报1228.xlsx"
        self.photo = self.root / "photo.jpg"
        self.photo.write_bytes(b"fake-jpeg")
        self.outside = self.root / "outside"
        self.outside.mkdir()
        self.other = self.outside / "other.jpg"
        self.other.write_bytes(b"other-jpeg")

    def tearDown(self):
        self.tmp.cleanup()

    def _records(self):
        return [
            Record(
                备注='=HYPERLINK("http://evil","click")',
                装车日期=datetime(2026, 12, 28, 9, 30),
                货品名称="+石膏废渣",
                车牌号="-蒙A12345D",
                司机姓名="@SUM(1+1)",
                皮重_吨=20.0, 毛重_吨=45.0, 净重_吨=25.0,
            )
        ]

    def test_formula_injection_from_ocr_text(self):
        create_daily_xlsx(self._records(), [{}], self.out, self.template,
                          image_paths=[self.photo],
                          workshop_name="=CMD|'/C calc'!A0")
        wb = load_workbook(self.out, data_only=False)
        try:
            ws = wb.active
            for coord in ("D3", "E3", "F3", "J3", "A1"):
                cell = ws[coord]
                self.assertNotEqual(cell.data_type, "f", coord)
                self.assertTrue(cell.value.startswith("'"), (coord, cell.value))
            # 总行合计公式仍应保持为公式
            self.assertEqual(ws["G6"].value, "=SUM(G3:G3)")
            self.assertEqual(ws["G6"].data_type, "f")
        finally:
            wb.close()

    def test_hyperlink_whitelist(self):
        create_daily_xlsx(
            self._records(), [{}, {}], self.out, self.template,
            image_paths=[self.photo, self.other],
            allowed_roots=[self.root],
        )
        wb = load_workbook(self.out)
        try:
            ws = wb.active
            self.assertEqual(ws["J3"].hyperlink.target, str(self.photo))
            self.assertIsNone(ws["J4"].hyperlink)
        finally:
            wb.close()

        # 越界图片路径不写超链接
        create_daily_xlsx(
            self._records(), [{}], self.out, self.template,
            image_paths=[self.other], allowed_roots=[self.root / "allowed_dir"],
        )
        wb = load_workbook(self.out)
        try:
            self.assertIsNone(wb.active["J3"].hyperlink)
        finally:
            wb.close()

    def test_atomic_replace_and_backup(self):
        create_daily_xlsx([Record(备注="FIRST")], [{}], self.out, self.template,
                          image_paths=[self.photo])
        create_daily_xlsx([Record(备注="SECOND")], [{}], self.out, self.template,
                          image_paths=[self.photo])
        backup = self.root / "日报1228.bak.xlsx"
        self.assertTrue(backup.exists())
        wb = load_workbook(self.out)
        try:
            self.assertEqual(wb.active["J3"].value, "SECOND | 查看照片")
        finally:
            wb.close()
        wb = load_workbook(backup)
        try:
            self.assertEqual(wb.active["J3"].value, "FIRST | 查看照片")
        finally:
            wb.close()
        self.assertFalse(list(self.root.glob(".日报1228_*")))

    def test_failure_preserves_existing_output(self):
        create_daily_xlsx([Record(备注="KEEP")], [{}], self.out, self.template,
                          image_paths=[self.photo])
        with self.assertRaises(FileNotFoundError):
            create_daily_xlsx([Record(备注="BAD")], [{}], self.out,
                              self.root / "missing.xlsx")
        wb = load_workbook(self.out)
        try:
            self.assertEqual(wb.active["J3"].value, "KEEP | 查看照片")
        finally:
            wb.close()
        self.assertFalse(list(self.root.glob(".日报1228_*")))

    def test_workbook_is_closed(self):
        real_load = load_workbook
        closed = []

        def spy_load(path, *args, **kwargs):
            wb = real_load(path, *args, **kwargs)
            orig_close = wb.close

            def close():
                closed.append(True)
                return orig_close()

            wb.close = close
            return wb

        with mock.patch("src.excel_io.load_workbook", side_effect=spy_load):
            create_daily_xlsx([Record(备注="X")], [{}], self.out, self.template)
        self.assertEqual(len(closed), 1)


if __name__ == "__main__":
    unittest.main()
