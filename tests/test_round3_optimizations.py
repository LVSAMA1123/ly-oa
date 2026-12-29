"""第三轮优化与修复的单元测试：box_thresh 透传、日报先筛后读、按图角度流水线。"""
from __future__ import annotations

import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path
from unittest import mock

import numpy as np

from src.config import Config
from src.main import _process_chunk
from src.ocr import recognize_cells
from src.summarize import _collect
from src.validate import ParseResult, Record
from src.workshop import WorkshopProfile


class TestRecognizeCellsThresh(unittest.TestCase):
    def test_box_thresh_passed_to_engine(self):
        seen = []
        engine = mock.Mock(return_value=(
            [([[0, 0], [10, 0], [10, 10], [0, 10]], "45.60", 0.95)], 0.01))

        def fake_get_engine(thresh):
            seen.append(thresh)
            return engine

        crop = np.zeros((20, 40, 3), dtype=np.uint8)
        with mock.patch("src.ocr.get_engine", side_effect=fake_get_engine):
            out = recognize_cells({"毛重": crop}, box_thresh=0.3)
        self.assertEqual(seen, [0.3])
        self.assertEqual(out["毛重"], ("45.60", 0.95))

    def test_default_thresh_is_0_5(self):
        seen = []
        engine = mock.Mock(return_value=(None, 0.01))
        with mock.patch("src.ocr.get_engine",
                        side_effect=lambda t: (seen.append(t), engine)[1]):
            recognize_cells({"毛重": np.zeros((8, 8, 3), dtype=np.uint8)})
        self.assertEqual(seen, [0.5])


class TestCollectReadsOnlyWinner(unittest.TestCase):
    def test_priority_beats_mtime_and_only_winner_is_read(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "示例车间A"
            day_dir = root / "2026年11月2日"
            day_dir.mkdir(parents=True)
            loser = day_dir / "固废填埋日统计表1102.xlsx"
            winner = day_dir / "示例车间A固废填埋日统计表1102.xlsx"
            loser.write_bytes(b"old")
            winner.write_bytes(b"new")
            # 让 loser 更新，验证 prio 仍优先于 mtime
            os.utime(loser, (2_000_000_000, 2_000_000_000))
            os.utime(winner, (1_000_000_000, 1_000_000_000))

            read = []

            def fake_read(path):
                read.append(path.name)
                return (3, 75.0) if path == winner else (99, 999.0)

            with mock.patch("src.summarize._read_daily", side_effect=fake_read):
                out = _collect([root])
            self.assertEqual(read, [winner.name])
            self.assertEqual(out, [("示例车间A", date(2026, 11, 2), 3, 75.0)])

    def test_same_priority_picks_latest_mtime(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "示例车间A"
            day_dir = root / "2026年11月2日"
            day_dir.mkdir(parents=True)
            older = day_dir / "固废填埋日统计表1102_1.xlsx"
            newer = day_dir / "固废填埋日统计表1102_2.xlsx"
            older.write_bytes(b"old")
            newer.write_bytes(b"new")
            os.utime(older, (1_000_000_000, 1_000_000_000))
            os.utime(newer, (2_000_000_000, 2_000_000_000))

            read = []
            with mock.patch("src.summarize._read_daily",
                            side_effect=lambda p: (read.append(p.name), (2, 50.0))[1]):
                out = _collect([root])
            self.assertEqual(read, [newer.name])
            self.assertEqual(out, [("示例车间A", date(2026, 11, 2), 2, 50.0)])


class TestOrientationPipeline(unittest.TestCase):
    """验证按图流水线与旧「按角度 barrier」在调用集合和最优角度上严格等价。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.images = [self.root / f"p{i}.jpg" for i in range(1, 5)]
        for p in self.images:
            p.write_bytes(b"fake")
        self.cfg = Config(
            日报_dir=None, reference_xlsx=None, template_path=None,
            log_dir=self.root, log_file=self.root / "run.log",
            input_roots=[self.root], confidence_threshold=0.85,
            default_driver_name="", workers=2,
        )
        self.profile = WorkshopProfile({})
        self.target = date(2026, 12, 28)
        self.calls: list[tuple[int, int]] = []
        self.lock = threading.Lock()
        # 各图片首次达到 _good_enough 的角度；None 表示四个方向都不够好
        self.good_at = {1: 0, 2: 180, 3: None, 4: 90}

    def tearDown(self):
        self.tmp.cleanup()

    def _fake_orientation(self, base, angle, cfg, template, profile, target_date=None):
        idx = base
        with self.lock:
            self.calls.append((idx, angle))
        good = self.good_at[idx] == angle
        rec = Record(
            装车日期=datetime(2026, 12, 28, 8 + angle // 90, idx),
            车牌号=f"蒙A0000{idx}D" if good else "",
            毛重_吨=45.0 if good else None,
            皮重_吨=20.0 if good else None,
            净重_吨=25.0 if good else None,
        )
        warnings = [] if good else ["字段不全"]
        return ParseResult(record=rec, warnings=warnings, yellow_marks={}, raw_fields={})

    def test_pipeline_matches_legacy_barrier_and_reuses_executor(self):
        created = []
        real_executor = ThreadPoolExecutor

        def spy_executor(*args, **kwargs):
            created.append(1)
            return real_executor(*args, **kwargs)

        with mock.patch("src.main.imread", side_effect=lambda p: int(p.stem[1:])), \
             mock.patch("src.main.preprocess_image", side_effect=lambda x: x), \
             mock.patch("src.main._try_orientation", side_effect=self._fake_orientation), \
             mock.patch("src.main._merge_orientation_fields",
                        side_effect=lambda best, cands, *a: best), \
             mock.patch("src.main._finalize",
                        side_effect=lambda p, pr, angle, *a: angle), \
             mock.patch("src.main.ThreadPoolExecutor", side_effect=spy_executor):
            got = _process_chunk(self.images, self.target, self.cfg, {}, self.profile, nw=2)

        # 线程池整批复用一次（而非每个阶段各建一次）
        self.assertEqual(len(created), 1)
        # 每张图尝试的角度与旧 barrier 逻辑一致
        expected_angles = {1: {0}, 2: {0, 90, 180}, 3: {0, 90, 180, 270}, 4: {0, 90}}
        actual_angles = {i: set() for i in expected_angles}
        for idx, angle in self.calls:
            actual_angles[idx].add(angle)
        self.assertEqual(actual_angles, expected_angles)
        # 结果顺序与最优角度一致
        self.assertEqual([(p.name, angle) for p, angle in got], [
            ("p1.jpg", 0), ("p2.jpg", 180), ("p3.jpg", 0), ("p4.jpg", 90),
        ])

    def test_single_worker_pipeline(self):
        with mock.patch("src.main.imread", side_effect=lambda p: int(p.stem[1:])), \
             mock.patch("src.main.preprocess_image", side_effect=lambda x: x), \
             mock.patch("src.main._try_orientation", side_effect=self._fake_orientation), \
             mock.patch("src.main._merge_orientation_fields",
                        side_effect=lambda best, cands, *a: best), \
             mock.patch("src.main._finalize",
                        side_effect=lambda p, pr, angle, *a: angle):
            got = _process_chunk(self.images, self.target, self.cfg, {}, self.profile, nw=1)
        self.assertEqual([(p.name, angle) for p, angle in got], [
            ("p1.jpg", 0), ("p2.jpg", 180), ("p3.jpg", 0), ("p4.jpg", 90),
        ])


if __name__ == "__main__":
    unittest.main()
