"""src.main._run_batch 单元测试：分批内存释放与结果顺序一致性。"""
from __future__ import annotations

import gc
import logging
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from openpyxl import Workbook, load_workbook

from src.config import Config
from src.main import _run_batch
from src.validate import ParseResult, Record
from src.workshop import WorkshopProfile


class _Tracked:
    """弱引用可观测的假预处理图像，用于验证批次结束后及时释放。"""


def _make_template(path: Path) -> None:
    wb = Workbook()
    ws = wb.active
    ws.cell(row=1, column=1, value="示例车间A 石膏日报")
    ws.cell(row=6, column=1, value="合计")
    wb.save(path)
    wb.close()


class RunBatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        (self.root / "logs").mkdir()
        self.template = self.root / "template.xlsx"
        _make_template(self.template)
        self.images = []
        for i in range(1, 6):
            p = self.root / f"photo_{i:02d}.jpg"
            p.write_bytes(b"fake")
            self.images.append(p)
        self.cfg = Config(
            日报_dir=None,
            reference_xlsx=self.template,
            template_path=self.root / "template.json",
            log_dir=self.root / "logs",
            log_file=self.root / "logs" / "run.log",
            input_roots=[self.root],
            confidence_threshold=0.85,
            default_driver_name="admin",
            workers=2,
        )
        self.profile = WorkshopProfile({})
        self.target = date(2026, 12, 28)
        self.tracked: list = []

    def tearDown(self):
        # 关闭 src.log 缓存的 FileHandler,否则 Windows 上临时日志无法删除
        name = f"lyoa_{self.cfg.log_file.resolve()}"
        logger = logging.getLogger(name)
        for handler in list(logger.handlers):
            handler.close()
            logger.removeHandler(handler)
        gc.collect()
        self.tmp.cleanup()

    def _fake_orientation(self, base, angle, cfg, template, profile, target_date=None):
        idx = self.obj_to_idx[id(base)]
        rec = Record(
            装车日期=datetime(2026, 12, 28, 9, idx),
            车牌号=f"蒙A0000{idx}D",
            毛重_吨=45.0, 皮重_吨=20.0, 净重_吨=25.0,
        )
        return ParseResult(record=rec, warnings=[], yellow_marks={}, raw_fields={})

    def _run_with_batch(self, batch_size: int):
        self.tracked = []
        self.obj_to_idx = {}

        def fake_imread(p: Path):
            obj = object()
            self.obj_to_idx[id(obj)] = int(p.stem.rsplit("_", 1)[1])
            return obj

        def fake_preprocess(img):
            obj = _Tracked()
            self.obj_to_idx[id(obj)] = self.obj_to_idx[id(img)]
            self.tracked.append(weak_ref(obj))
            return obj

        out = self.root / f"out_bs{batch_size}.xlsx"
        with mock.patch("src.main.imread", side_effect=fake_imread), \
             mock.patch("src.main.preprocess_image", side_effect=fake_preprocess), \
             mock.patch("src.main._try_orientation", side_effect=self._fake_orientation):
            result = _run_batch(self.images, self.target, self.cfg, {}, out,
                                self.profile, batch_size=batch_size)
        return result, out

    def _read_plates(self, path: Path):
        wb = load_workbook(path)
        try:
            ws = wb.active
            return [ws.cell(row=r, column=5).value for r in range(3, 8)]
        finally:
            wb.close()

    def test_chunking_order_and_memory_release(self):
        chunks = []
        real_process_chunk = __import__("src.main", fromlist=["_process_chunk"])._process_chunk

        def spy_chunk(chunk, *args, **kwargs):
            chunks.append(len(chunk))
            return real_process_chunk(chunk, *args, **kwargs)

        with mock.patch("src.main._process_chunk", side_effect=spy_chunk):
            result, out = self._run_with_batch(2)
        self.assertEqual(result, (5, 0, 0))
        self.assertEqual(chunks, [2, 2, 1])
        self.assertEqual(self._read_plates(out), [f"蒙A0000{i}D" for i in range(1, 6)])

        gc.collect()
        self.assertTrue(all(ref() is None for ref in self.tracked),
                        "预处理图像在批次结束后仍被引用")

    def test_results_match_single_batch(self):
        res_small, out_small = self._run_with_batch(2)
        res_large, out_large = self._run_with_batch(100)
        self.assertEqual(res_small, res_large)
        self.assertEqual(self._read_plates(out_small), self._read_plates(out_large))

    def test_batch_size_clamped_to_one(self):
        chunks = []
        real_process_chunk = __import__("src.main", fromlist=["_process_chunk"])._process_chunk

        def spy_chunk(chunk, *args, **kwargs):
            chunks.append(len(chunk))
            return real_process_chunk(chunk, *args, **kwargs)

        with mock.patch("src.main._process_chunk", side_effect=spy_chunk):
            result, out = self._run_with_batch(0)
        self.assertEqual(result, (5, 0, 0))
        self.assertEqual(chunks, [1, 1, 1, 1, 1])


def weak_ref(obj):
    import weakref
    return weakref.ref(obj)


if __name__ == "__main__":
    unittest.main()
