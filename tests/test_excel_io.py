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
from openpyxl.styles import Border, Side

from src.excel_io import create_daily_xlsx
from src.validate import Record


def _make_template(path: Path, data_rows: int = 3) -> None:
    wb = Workbook()
    ws = wb.active
    ws.cell(row=1, column=1, value="示例车间A 石膏日报")
    ws.merge_cells("A1:J1")
    for c in range(1, 11):
        ws.cell(row=2, column=c, value=f"表头{c}")
    last_data = 2 + data_rows
    for r in range(3, last_data + 1):
        ws.cell(row=r, column=1, value=r - 2)
    total = last_data + 1
    thin = Border(bottom=Side(style="thin"))
    for r in range(2, total + 1):
        for c in range(1, 11):
            ws.cell(row=r, column=c).border = thin
    ws.cell(row=total, column=1, value="合计")
    ws.merge_cells(start_row=total, start_column=2, end_row=total, end_column=6)
    ws.cell(row=total, column=7, value=f"=SUM(G3:G{last_data})")
    ws.cell(row=total, column=8, value=f"=SUM(H3:H{last_data})")
    ws.cell(row=total, column=9, value=f"=SUM(I3:I{last_data})")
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
            # 合计行紧跟最后一条数据,公式仍应保持为公式
            self.assertEqual(ws["A4"].value, "合计")
            self.assertEqual(ws["G4"].value, "=SUM(G3:G3)")
            self.assertEqual(ws["G4"].data_type, "f")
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

    def test_trims_unused_template_rows_and_keeps_styles(self):
        tpl = self.root / "large_template.xlsx"
        _make_template(tpl, data_rows=10)
        recs = [Record(备注=f"R{i}", 净重_吨=10.0 + i) for i in range(2)]
        create_daily_xlsx(recs, [{}, {}], self.out, tpl)
        wb = load_workbook(self.out)
        try:
            ws = wb.active
            self.assertEqual(ws.max_row, 5)  # 表头 2 行 + 数据 2 行 + 合计 1 行
            self.assertEqual(ws["A3"].value, 1)
            self.assertEqual(ws["A4"].value, 2)
            self.assertEqual(ws["A5"].value, "合计")
            self.assertEqual(ws["B5"].value, '=COUNTA(A3:A4)&"条记录"')
            self.assertEqual(ws["I5"].value, "=SUM(I3:I4)")
            self.assertIn("B5:F5", {str(r) for r in ws.merged_cells.ranges})
            # 数据行与合计行样式未丢失
            self.assertEqual(ws["A3"].border.bottom.style, ws["A5"].border.bottom.style)
            self.assertTrue(all(ws.cell(row=r, column=1).value is not None
                                for r in range(1, ws.max_row + 1)))
        finally:
            wb.close()

    def test_expands_when_records_exceed_template_rows(self):
        tpl = self.root / "small_template.xlsx"
        _make_template(tpl, data_rows=3)
        recs = [Record(备注=f"R{i}") for i in range(8)]
        create_daily_xlsx(recs, [{}] * 8, self.out, tpl)
        wb = load_workbook(self.out)
        try:
            ws = wb.active
            self.assertEqual(ws.max_row, 11)
            self.assertEqual(ws["A10"].value, 8)
            self.assertEqual(ws["A11"].value, "合计")
            self.assertEqual(ws["B11"].value, '=COUNTA(A3:A10)&"条记录"')
            self.assertIn("B11:F11", {str(r) for r in ws.merged_cells.ranges})
            # 新增行补齐了边框样式
            self.assertEqual(ws["A10"].border.bottom.style, ws["A3"].border.bottom.style)
        finally:
            wb.close()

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
