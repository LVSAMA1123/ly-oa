"""时间真实性与车间版式配置一致性回归测试."""
from __future__ import annotations

import unittest
from datetime import date, datetime, time
from unittest.mock import patch

import numpy as np

import src.locate as locate
from src.validate import COL_装车时间, _parse_dt, parse_and_check
from src.workshop import load_profile


class _TimeTruthfulnessTest(unittest.TestCase):
    def test_parse_dt_rejects_short_year_fallback(self):
        """兜底数字串首位必须是 4 位年份，避免把 29/1229 当成年份。"""
        self.assertIsNone(_parse_dt("29 12 29 08 42 47"))
        self.assertEqual(_parse_dt("2026-12-29 08:42:47"),
                         datetime(2026, 12, 29, 8, 42, 47))

    def test_rejects_receipt_date_different_from_folder(self):
        """票据上的完整日期与目录日期不符时拒绝并标黄，不拼进当日日报。"""
        pr = parse_and_check(
            {"检毛": ("2026-12-28 15:30:00", 0.92)},
            target_date=date(2026, 12, 29),
        )
        self.assertEqual(pr.record.装车日期, datetime(2026, 12, 29, 0, 0))
        self.assertIn(COL_装车时间, pr.yellow_marks)
        self.assertTrue(any("日期" in x and "不符" in x for x in pr.warnings))

    def test_conflicting_check_times_never_silently_pick_year_as_hhmm(self):
        """复现 12-29 静默错值：检毛被误读为 20:26，应改用带完整日期的检皮。"""
        pr = parse_and_check(
            {"检毛": ("20:26", 0.95),
             "检皮": ("2026-12-29 08:29:34", 0.90)},
            target_date=date(2026, 12, 29),
        )
        self.assertEqual(pr.record.装车日期, datetime(2026, 12, 29, 8, 29, 34))
        self.assertNotEqual(pr.record.装车日期.time(), time(20, 26))
        self.assertTrue(any("冲突" in x for x in pr.warnings))

    def test_two_ambiguous_times_conflict_is_yellow_not_silent(self):
        """两条只有时间且相差 >4h 时标黄交人工，不静默选一条。"""
        pr = parse_and_check(
            {"检毛": ("20:26", 0.9), "检皮": ("08:29:34", 0.9)},
            target_date=date(2026, 12, 29),
        )
        self.assertIn(COL_装车时间, pr.yellow_marks)
        self.assertEqual(pr.record.装车日期.time(), time.min)
        self.assertTrue(any("冲突" in x for x in pr.warnings))

    def test_no_timestamp_fallback_leaves_trace(self):
        """编号时间戳兜底必须留 warning，方便核查非直接读到的时间。"""
        pr = parse_and_check(
            {"编号": ("XMG20261229072425", 0.88)},
            profile=load_profile("环保车间"),
            target_date=date(2026, 12, 29),
        )
        self.assertEqual(pr.record.装车日期, datetime(2026, 12, 29, 7, 24, 25))
        self.assertTrue(any("编号时间戳" in x for x in pr.warnings))

    def test_no_timestamp_from_other_date_ignored(self):
        pr = parse_and_check(
            {"编号": ("XMG20261228072425", 0.88)},
            profile=load_profile("环保车间"),
            target_date=date(2026, 12, 29),
        )
        self.assertEqual(pr.record.装车日期.time(), time.min)
        self.assertIn(COL_装车时间, pr.yellow_marks)


class _WorkshopProfileConsistencyTest(unittest.TestCase):
    def test_liuchejian_profile_matches_sw_receipt(self):
        p = load_profile("六车间")
        self.assertEqual(p.number_format, "sw")
        self.assertEqual(p.boundaries, ["发货单位", "收货单位"])
        self.assertEqual(p.date_field, "检毛")
        self.assertEqual(p.time_row_fallback["mode"], "line_strip")
        self.assertEqual(p.time_row_fallback["anchor_labels"], ["发货", "收货"])
        self.assertEqual(p.time_row_fallback["rows"]["检毛"]["offset"], -1.0)
        self.assertEqual(p.time_row_fallback["rows"]["检皮"]["offset"], -2.0)

    def test_huanbao_profile_matches_grid_receipt(self):
        p = load_profile("环保车间")
        self.assertEqual(p.number_format, "xmg")
        self.assertEqual(p.date_field, "检毛")
        self.assertEqual(p.boundaries, ["发货", "收货"])
        roi = p.roi_fallback
        self.assertEqual(roi["mode"], "row_grid")
        self.assertNotIn("anchor_fields", roi)
        self.assertEqual(roi["x_range"], [0.16, 0.44])
        self.assertEqual(roi["rows"]["净重"]["offset"], 1.0)

    def test_weight_time_label_never_anchors_weight_field(self):
        """「毛重时间」不能被当成「毛重」标签框，防止日期灌进重量列。"""
        def _box(x0, y0, x1, y1):
            return [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]

        items = [
            (_box(200, 100, 340, 140), "毛重时间：2026-12-29 08:42:47", 0.95),
            (_box(200, 200, 290, 240), "毛重：48380", 0.90),
            (_box(400, 200, 470, 240), "48380", 0.88),
        ]
        with patch.object(locate, "get_engine", return_value=lambda img: (items, None)):
            out = locate.extract_fields(np.zeros((400, 800, 3), dtype=np.uint8),
                                        load_profile("六车间"))
        self.assertIn("48380", out.get("毛重", ("", 0))[0])
        self.assertNotIn("2026", out.get("毛重", ("", 0))[0])


if __name__ == "__main__":
    unittest.main()
