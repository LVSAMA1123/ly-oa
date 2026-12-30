"""时间解析年份误读修复 + 六车间小字时间行细条兜底的单元测试。"""
from __future__ import annotations

import unittest
from datetime import date, datetime, time
from pathlib import Path
from unittest import mock

import numpy as np

from src.locate import _norm, _time_row_fallback
from src.validate import COL_装车时间, _normalize_time_sep, _parse_dt, _parse_time_only, parse_and_check
from src.workshop import WorkshopProfile, load_profile

_REAL_PHOTOS = Path(r"C:/Users/liu/Desktop/两车间群发/六车间/2026年12月29日")
_REAL_EXPECTED = {
    # 整图漏检「毛重时间/皮重时间」两行小字，需细条兜底
    "微信图片_20261229142918_4527_80.jpg": time(14, 29, 49),
    "微信图片_20261229155942_4550_80.jpg": time(15, 45, 3),
    "微信图片_20261229165149_4566_80.jpg": time(16, 33, 20),
    # 检毛时间含全角冒号，曾被误解析成年份 20:26
    "微信图片_20261229084219_4462_80.jpg": time(8, 42, 47),
    "微信图片_20261229154721_4546_80.jpg": time(15, 47, 55),
    "微信图片_20261229172923_4578_80.jpg": time(17, 29, 46),
    "微信图片_20261229174942_4588_80.jpg": time(17, 49, 19),
}


def _item(text: str, yc: float, x0: float = 180.0, x1: float = 610.0,
          conf: float = 0.85) -> dict:
    return {
        "text": text, "norm": _norm(text), "conf": conf,
        "x0": x0, "x1": x1, "xc": (x0 + x1) / 2.0,
        "yc": yc, "h": 40.0,
    }


class _TimeParsingTest(unittest.TestCase):
    def test_normalize_fullwidth_separators(self):
        self.assertEqual(_normalize_time_sep("2026-12-2908：42：47"), "2026-12-2908:42:47")
        self.assertEqual(_normalize_time_sep("2026。12。29"), "2026.12.29")

    def test_parse_dt_fullwidth_and_missing_colons(self):
        cases = [
            ("2026-12-2908：42：47", datetime(2026, 12, 29, 8, 42, 47)),
            ("2026-12-2915：4755", datetime(2026, 12, 29, 15, 47, 55)),
            ("2026-12-291729：46", datetime(2026, 12, 29, 17, 29, 46)),
            ("2026-12-2917：49:19", datetime(2026, 12, 29, 17, 49, 19)),
            ("2026-12-29 14:29:49", datetime(2026, 12, 29, 14, 29, 49)),
            ("2026-12-2908:29:34", datetime(2026, 12, 29, 8, 29, 34)),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(_parse_dt(text), expected)

    def test_parse_time_only_never_reads_year_as_hhmm(self):
        self.assertEqual(_parse_time_only("2026-12-2908：42：47"), time(8, 42, 47))
        self.assertEqual(_parse_time_only("2026-12-2915：4755"), time(15, 47, 55))
        self.assertEqual(_parse_time_only("2026-12-291729：46"), time(17, 29, 46))
        self.assertEqual(_parse_time_only("09:34:12"), time(9, 34, 12))
        self.assertIsNone(_parse_time_only("2026-12-29"))
        self.assertIsNone(_parse_time_only("2026"))

    def test_parse_and_check_prefers_correct_fullwidth_check_time(self):
        pr = parse_and_check({
            "车号": ("蒙K04116D", 0.88),
            "检毛": ("2026-12-2908：42：47", 0.88),
            "检皮": ("2026-12-2908:29:34", 0.89),
            "皮重": ("22860", 0.85),
            "毛重": ("48380", 0.85),
            "净重": ("25520", 0.85),
        }, conf_threshold=0.85, target_date=date(2026, 12, 29))
        self.assertEqual(pr.record.装车日期,
                         datetime(2026, 12, 29, 8, 42, 47))
        self.assertEqual(pr.yellow_marks, {})


class _TimeRowFallbackTest(unittest.TestCase):
    def setUp(self):
        self.profile = load_profile("六车间")
        self.cfg = {
            "mode": "line_strip",
            "anchor_labels": ["发货", "收货"],
            "line_h_ratio": 1.0,
            "x_range": [0.12, 0.78],
            "min_conf": 0.55,
            "rows": {
                "检皮": {"anchor": 0, "offset": -2.0},
                "检毛": {"anchor": 0, "offset": -1.0},
            },
        }
        # 发货 yc=1695, 收货 yc=1810 → h=115
        # 检皮 target=1465 → strip [1408,1523] == 检皮的日期时间
        # 检毛 target=1580 → strip [1523,1638] == 检毛的日期时间
        self.items = [
            _item("发货单位：六车间", 1695.0),
            _item("收货单位：聚鑫环保", 1810.0),
        ]
        self.img = np.zeros((2133, 1200, 3), dtype=np.uint8)

    def test_profile_loads_time_row_fallback(self):
        self.assertEqual(self.profile.time_row_fallback.get("mode"), "line_strip")
        self.assertEqual(self.profile.time_row_fallback["rows"]["检毛"]["offset"], -1.0)
        self.assertEqual(WorkshopProfile({}).time_row_fallback, {})

    def test_fills_missing_time_rows_from_strips(self):
        calls = []

        def _engine(crop):
            calls.append(crop.shape)
            y0 = 1408 if len(calls) == 1 else 1523
            boxes = [[10, 0], [200, 0], [200, 40], [10, 40]]
            if len(calls) == 1:
                res = [(boxes, "皮重时间：", "0.83"),
                       (boxes, "2026-12-29 14:17:30", "0.82")]
            else:
                res = [(boxes, "毛重时间：", "0.83"),
                       (boxes, "2026-12-29 14:29:49", "0.87")]
            return res, 0.01

        out = {"检毛": ("", 0.0), "检皮": ("", 0.0)}
        with mock.patch("src.locate.get_engine", return_value=_engine):
            _time_row_fallback(self.img, self.items, out, self.profile)
        self.assertEqual(out["检皮"][0], "2026-12-29 14:17:30")
        self.assertAlmostEqual(out["检皮"][1], 0.82)
        self.assertEqual(out["检毛"][0], "2026-12-29 14:29:49")
        self.assertAlmostEqual(out["检毛"][1], 0.87)
        self.assertEqual(len(calls), 2)

    def test_skips_when_fields_present_and_rejects_non_time(self):
        with mock.patch("src.locate.get_engine") as eng:
            _time_row_fallback(self.img, self.items,
                               {"检毛": ("2026-12-29 14:29:49", 0.8),
                                "检皮": ("2026-12-29 14:17:30", 0.8)},
                               self.profile)
            eng.assert_not_called()

        boxes = [[10, 0], [200, 0], [200, 40], [10, 40]]
        with mock.patch("src.locate.get_engine",
                        return_value=lambda crop: ([(boxes, "发货单位：六车间", "0.9")], 0.01)):
            out = {"检毛": ("", 0.0), "检皮": ("", 0.0)}
            _time_row_fallback(self.img, self.items, out, self.profile)
        self.assertEqual(out["检毛"], ("", 0.0))
        self.assertEqual(out["检皮"], ("", 0.0))


@unittest.skipUnless(_REAL_PHOTOS.is_dir(), "真实收料单照片目录不存在")
class _RealPhotoRegressionTest(unittest.TestCase):
    """7 张真实问题照片端到端回归：0 标黄、时间与人工核对一致。"""

    def test_time_rows_and_fullwidth_colons(self):
        from src.config import Config
        from src.main import process_one
        cfg = Config.load()
        for name, expected in _REAL_EXPECTED.items():
            with self.subTest(photo=name), mock.patch("builtins.print"):
                pr = process_one(_REAL_PHOTOS / name, cfg, {},
                                 load_profile("六车间"), date(2026, 12, 29))
                self.assertEqual(pr.record.装车日期.time(), expected)
                self.assertEqual(pr.yellow_marks, {})


if __name__ == "__main__":
    unittest.main()
