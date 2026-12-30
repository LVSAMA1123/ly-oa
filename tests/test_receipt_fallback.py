"""收料单标签漏检修复的单元测试：ROI 行锚点兜底、车牌形近纠偏、跨角度重量映射与离群纠正。"""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from src.config import Config
from src.locate import (
    _is_time_item, _norm, _roi_candidate_score, _roi_fallback_extract, roi_row_targets,
)
from src.main import (
    _field_trustworthy, _merge_orientation_fields, _process_chunk, _yellow_detail,
)
from src.template import load_template
from src.validate import COL_车牌, COL_毛重, parse_and_check
from src.workshop import WorkshopProfile, load_profile

_REAL_PHOTOS = Path(r"C:/Users/liu/Desktop/两车间群发/环保车间/2026年12月28日")
_REAL_EXPECTED = {
    "微信图片_20261228093300_10318_111.jpg": ("蒙B15423D", 48.64, 21.90, 26.74),
    "微信图片_20261228131529_10350_111.jpg": ("蒙B15852D", 46.66, 22.08, 24.58),
    "微信图片_20261228135629_10359_111.jpg": ("蒙B15856D", 46.04, 20.30, 25.74),
    "微信图片_20261228185029_10384_111.jpg": ("蒙B11807D", 45.90, 20.98, 24.92),
}


def _item(text: str, x0: float, x1: float, yc: float, conf: float = 0.8) -> dict:
    return {
        "text": text, "norm": _norm(text), "conf": conf,
        "x0": x0, "x1": x1, "xc": (x0 + x1) / 2.0,
        "yc": yc, "h": 30.0,
    }


class _RoiHelpersTest(unittest.TestCase):
    def test_workshop_profile_loads_roi_fallback(self):
        p = load_profile("环保车间")
        self.assertEqual(p.roi_fallback.get("mode"), "row_grid")
        self.assertNotIn("anchor_fields", p.roi_fallback)  # 锚点由 _is_time_item 动态判定
        self.assertIn("净重", p.roi_fallback["rows"])
        self.assertEqual(WorkshopProfile({}).roi_fallback, {})

    def test_is_time_item_rejects_labels_and_number(self):
        self.assertTrue(_is_time_item(_item("2026-12-28 09:35:28", 500, 860, 1100)))
        self.assertTrue(_is_time_item(_item("2026-12-2813:59:51", 500, 860, 1100)))
        self.assertFalse(_is_time_item(_item("检毛时间09:35:28", 500, 860, 1100)))
        self.assertFalse(_is_time_item(_item("编号：XMG2026122809352", 80, 500, 900)))
        self.assertFalse(_is_time_item(_item("打印时间：2026/12/28", 400, 800, 1500)))

    def test_roi_row_targets_with_two_anchors(self):
        roi = {"default_row_h": 0.05, "rows": {
            "车号": {"anchor": 0, "offset": -1.0},
            "毛重": {"anchor": 0, "offset": 0.0},
            "皮重": {"anchor": 1, "offset": 0.0},
            "净重": {"anchor": 1, "offset": 1.4},
        }}
        anchors = [_item("2026-12-28 09:35:28", 500, 860, 1100),
                   _item("2026-12-28 09:03:12", 500, 860, 1200)]
        targets, h = roi_row_targets(roi, anchors, 2000)
        self.assertEqual(h, 100.0)
        self.assertEqual(targets["车号"], 1000.0)
        self.assertEqual(targets["毛重"], 1100.0)
        self.assertEqual(targets["皮重"], 1200.0)
        self.assertAlmostEqual(targets["净重"], 1340.0)

    def test_roi_row_targets_without_anchors(self):
        roi = {"default_row_h": 0.05, "rows": {"毛重": {"anchor": 0, "offset": 0.0}}}
        targets, h = roi_row_targets(roi, [], 2000)
        self.assertEqual(h, 100.0)
        self.assertEqual(targets["毛重"], 1000.0)

    def test_roi_candidate_score(self):
        self.assertEqual(_roi_candidate_score("毛重", "46040"), 2)
        self.assertEqual(_roi_candidate_score("毛重", "发货"), 0)
        self.assertEqual(_roi_candidate_score("车号", "紫B15423D"), 2)
        self.assertEqual(_roi_candidate_score("净重", "发货"), 0)

    def test_roi_fallback_fills_missing_and_keeps_existing(self):
        items = [
            _item("2026-12-28 09:35:28", 500, 860, 1100, 0.80),
            _item("2026-12-28 09:03:12", 500, 860, 1200, 0.82),
            _item("紫B15423D", 190, 350, 1000, 0.74),
            _item("18640", 230, 330, 1100, 0.80),
            _item("21900", 230, 330, 1200, 0.83),
            _item("发货", 390, 460, 1300, 0.67),  # 同带内的非数值标签需排除
            _item("26740", 230, 330, 1340, 0.75),
        ]
        out = {
            "检毛": ("2026-12-28 09:35:28", 0.80),
            "检皮": ("2026-12-28 09:03:12", 0.82),
            "毛重": ("48640", 0.90),  # 已有可信结果不得覆盖
        }
        _roi_fallback_extract(items, out, load_profile("环保车间"), 2000, 1000)
        self.assertEqual(out["车号"][0], "紫B15423D")
        self.assertEqual(out["毛重"][0], "48640")
        self.assertEqual(out["皮重"][0], "21900")
        self.assertEqual(out["净重"][0], "26740")

    def test_roi_fallback_inactive_without_time_anchor(self):
        items = [_item("18640", 230, 330, 1100, 0.80)]
        out = {"检毛": ("", 0.0)}
        _roi_fallback_extract(items, out, load_profile("环保车间"), 2000, 1000)
        self.assertEqual(out["检毛"][0], "")


class _ValidationFixTest(unittest.TestCase):
    def test_plate_confusion_correction(self):
        pr = parse_and_check({"车号": ("紫B15423D", 0.74)})
        self.assertEqual(pr.record.车牌号, "蒙B15423D")
        self.assertEqual(parse_and_check({"车号": ("深B15852D", 0.71)}).record.车牌号,
                         "蒙B15852D")
        # 非形近首字不得误纠
        self.assertIsNone(parse_and_check({"车号": ("粤B15852D", 0.71)}).record.车牌号)

    def test_single_outlier_weight_correction(self):
        raw = {"车号": ("蒙B15423D", 0.8),
               "毛重": ("18640", 0.8), "皮重": ("21900", 0.83), "净重": ("26740", 0.75)}
        pr = parse_and_check(raw)
        self.assertEqual((pr.record.毛重_吨, pr.record.皮重_吨, pr.record.净重_吨),
                         (48.64, 21.9, 26.74))
        self.assertNotIn(COL_毛重, pr.yellow_marks)
        self.assertTrue(any("毛重离群" in w for w in pr.warnings))

    def test_multiple_conflicts_are_not_auto_corrected(self):
        raw = {"毛重": ("46040", 0.8), "皮重": ("22800", 0.8), "净重": ("25740", 0.8)}
        pr = parse_and_check(raw)
        self.assertEqual((pr.record.毛重_吨, pr.record.皮重_吨, pr.record.净重_吨),
                         (46.04, 22.8, 25.74))
        self.assertIn("I", pr.yellow_marks)  # 无法判定离群，交给人工核对

    def test_yellow_detail_lists_columns_and_reasons(self):
        detail = _yellow_detail({COL_车牌: "车牌未识别", COL_毛重: "毛重未识别"})
        self.assertIn("E:车牌未识别", detail)
        self.assertIn("H:毛重未识别", detail)


class _MergeAndFieldTrustTest(unittest.TestCase):
    def setUp(self):
        with tempfile.TemporaryDirectory() as td:
            self.log_file = Path(td) / "run.log"
        self.cfg = Config(
            日报_dir=None, reference_xlsx=Path("t.xlsx"), template_path=Path("template.json"),
            log_dir=self.log_file.parent, log_file=self.log_file,
            input_roots=[], confidence_threshold=0.85,
            default_driver_name="", workers=2,
        )
        self.profile = load_profile("环保车间")
        self.target = date(2026, 12, 28)

    def test_field_trustworthy_accepts_time_and_kg_for_check_fields(self):
        self.assertTrue(_field_trustworthy("检毛", "2026-12-28 13:19:01", 0.9))
        self.assertTrue(_field_trustworthy("检毛", "46660", 0.79))
        self.assertTrue(_field_trustworthy("检皮", "22080", 0.76))
        self.assertFalse(_field_trustworthy("检皮", "司磅员：admin", 0.85))
        self.assertFalse(_field_trustworthy("毛重", "9999", 0.9))

    def test_merge_maps_check_weight_and_keeps_time_field(self):
        best = parse_and_check({
            "车号": ("深B15852D", 0.71),
            "检毛": ("2026-12-28 13:19:01", 0.90),
            "检皮": ("2026-12-28 12:18:42", 0.91),
            "净重": ("24580", 0.83),
        }, profile=self.profile, target_date=self.target)
        rotated = parse_and_check({
            "检毛": ("46660", 0.79),
            "检皮": ("22080", 0.76),
        }, profile=self.profile, target_date=self.target)
        merged = _merge_orientation_fields(best, [rotated], self.cfg,
                                           self.profile, self.target)
        self.assertEqual((merged.record.车牌号, merged.record.毛重_吨,
                          merged.record.皮重_吨, merged.record.净重_吨),
                         ("蒙B15852D", 46.66, 22.08, 24.58))
        self.assertEqual(merged.yellow_marks, {})
        self.assertEqual(merged.raw_fields["检毛"][0], "2026-12-28 13:19:01")

    def test_merge_recovers_outlier_gross_weight(self):
        best = parse_and_check({
            "车号": ("蒙B15423D", 0.8),
            "检毛": ("2026-12-28 09:35:28", 0.80),
            "检皮": ("2026-12-28 09:03:12", 0.82),
            "皮重": ("21900", 0.83),
            "净重": ("26740", 0.75),
        }, profile=self.profile, target_date=self.target)
        rotated = parse_and_check({"检毛": ("18640", 0.90)},
                                  profile=self.profile, target_date=self.target)
        merged = _merge_orientation_fields(best, [rotated], self.cfg,
                                           self.profile, self.target)
        self.assertEqual(merged.record.毛重_吨, 48.64)
        self.assertEqual(merged.yellow_marks, {})

    def test_merge_rejects_inconsistent_weight_without_cross_check(self):
        best = parse_and_check({
            "车号": ("蒙B15423D", 0.8),
            "检毛": ("2026-12-28 09:35:28", 0.80),
            "检皮": ("2026-12-28 09:03:12", 0.82),
            "皮重": ("21900", 0.83),
        }, profile=self.profile, target_date=self.target)
        rotated = parse_and_check({"检毛": ("18640", 0.90)},
                                  profile=self.profile, target_date=self.target)
        merged = _merge_orientation_fields(best, [rotated], self.cfg,
                                           self.profile, self.target)
        self.assertIsNone(merged.record.毛重_吨)
        self.assertNotIn(COL_毛重, merged.raw_fields)


@unittest.skipUnless(_REAL_PHOTOS.is_dir(), "真实收料单照片目录不存在")
class _RealPhotoRegressionTest(unittest.TestCase):
    """4 张曾标黄的真实照片端到端回归：与人工补录值一致且不再标黄。"""

    def test_four_yellow_photos_are_recognized(self):
        cfg = Config.load()
        with tempfile.TemporaryDirectory() as td:
            cfg.log_file = Path(td) / "run.log"
            tpl = load_template(cfg.template_path)
            profile = load_profile("环保车间")
            for name, expected in _REAL_EXPECTED.items():
                with self.subTest(photo=name), mock.patch("builtins.print"):
                    _, pr = _process_chunk([_REAL_PHOTOS / name], date(2026, 12, 28),
                                           cfg, tpl, profile, nw=1)[0]
                    got = (pr.record.车牌号, pr.record.毛重_吨,
                           pr.record.皮重_吨, pr.record.净重_吨)
                    self.assertEqual(got, expected)
                    self.assertEqual(pr.yellow_marks, {})


if __name__ == "__main__":
    unittest.main()
