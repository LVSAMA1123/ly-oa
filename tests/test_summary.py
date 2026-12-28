"""src.summarize 单元测试：备份不重复统计、汇总原子写与句柄关闭。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from openpyxl import Workbook, load_workbook

from src.summarize import _collect, summarize_roots


def _make_daily(path: Path, net: float = 25.0) -> None:
    wb = Workbook()
    ws = wb.active
    ws.cell(row=1, column=1, value="石膏日报")
    for c in range(1, 10):
        ws.cell(row=2, column=c, value=f"表头{c}")
    ws.cell(row=3, column=1, value=1)
    ws.cell(row=3, column=2, value=datetime(2026, 12, 28))
    ws.cell(row=3, column=9, value=net)
    ws.cell(row=4, column=1, value="合计")
    ws.cell(row=4, column=9, value="=SUM(I3:I3)")
    wb.save(path)
    wb.close()


def _make_summary_template(path: Path) -> None:
    wb = Workbook()
    ws = wb.active
    ws.cell(row=1, column=1, value="石膏统计（2026.12.01至2026.12.31）")
    ws.cell(row=3, column=1, value="序号")
    ws.cell(row=4, column=1, value=1)
    ws.cell(row=5, column=1, value="合计")
    wb.save(path)
    wb.close()


class SummaryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.workshop = self.root / "环保车间"
        self.workshop.mkdir()
        self.tpl = self.root / "汇总模板.xlsx"
        _make_summary_template(self.tpl)
        self.out = self.root / "out" / "summary.xlsx"

    def tearDown(self):
        self.tmp.cleanup()

    def test_backup_not_counted_twice(self):
        name = "固废填埋日统计表1228"
        _make_daily(self.workshop / f"{name}.xlsx")
        _make_daily(self.workshop / f"{name}.bak.xlsx")
        rows = _collect([self.workshop])
        self.assertEqual(len(rows), 1)
        _, day, count, net = rows[0]
        self.assertEqual((day.month, day.day, count, net), (12, 28, 1, 25.0))

    def test_formula_escape_atomic_write_and_close(self):
        _make_daily(self.workshop / "固废填埋日统计表1228.xlsx")
        day = date(2026, 12, 28)
        closed = []
        real_load = load_workbook

        def spy_load(path, *args, **kwargs):
            wb = real_load(path, *args, **kwargs)
            orig_close = wb.close

            def close():
                closed.append(True)
                return orig_close()

            wb.close = close
            return wb

        with mock.patch("src.summarize.load_workbook", side_effect=spy_load), \
             mock.patch("src.excel_io.load_workbook", side_effect=spy_load):
            used, out = summarize_roots([self.workshop], day, day,
                                        "环保车间", "环保车间", self.tpl,
                                        self.out, goods_name="=HYPERLINK(\"http://evil\")")
        self.assertEqual(used, 1)
        self.assertEqual(len(closed), 2)  # _read_daily + 汇总工作簿
        wb = load_workbook(out)
        try:
            cell = wb.active["C4"]
            self.assertNotEqual(cell.data_type, "f")
            self.assertTrue(cell.value.startswith("'"))
        finally:
            wb.close()

        # 二次生成会留下可直接打开的 .bak.xlsx 备份
        summarize_roots([self.workshop], day, day, "环保车间", "环保车间",
                        self.tpl, self.out)
        self.assertTrue((self.out.parent / "summary.bak.xlsx").exists())
        self.assertFalse(list(self.out.parent.glob(".summary_*")))


if __name__ == "__main__":
    unittest.main()
