"""RapidOCR 包装:把每个字段子图识别成 (text, confidence) 元组."""
from __future__ import annotations

import os

# 优化 B:限制单次 OCR 的线程数,避免并行时线程池过度抢占。
# 注意:RapidOCR 的 onnxruntime 会话默认 intra_op_num_threads=-1(用满所有核),
# 并发跑多张图时反而会互相抢占、吞吐下降;这里固定为 2 线程/次,
# 配合 config.ini 的 workers(并行张数)把多核吃满,整体更快。
os.environ.setdefault("OMP_NUM_THREADS", "2")
os.environ.setdefault("MKL_NUM_THREADS", "2")

import numpy as np
from rapidocr_onnxruntime import RapidOCR

# OpenCV 内部的 Hough/Canny/resize 也默认用满所有核,并行时同样会抢占。
import cv2
cv2.setNumThreads(2)


_engines: dict[float, RapidOCR] = {}


def get_engine(box_thresh: float = 0.5) -> RapidOCR:
    """按检测阈值缓存 OCR 引擎(六车间 ocr_box_thresh=0.3 用于识别小字时间行)."""
    key = round(float(box_thresh), 3)
    eng = _engines.get(key)
    if eng is None:
        eng = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1,
                       box_thresh=key)
        _engines[key] = eng
    return eng


def recognize_cells(cells: dict[str, np.ndarray],
                    box_thresh: float = 0.5) -> dict[str, tuple[str, float]]:
    """对每个字段子图跑 OCR,返回 {字段名: (识别文本, 置信度)}.

    若字段无识别结果,返回 ("", 0.0).同格子内多段文字合并(从左到右拼接),
    取整体置信度(各段平均).
    """
    engine = get_engine()
    out: dict[str, tuple[str, float]] = {}
    for name, crop in cells.items():
        if crop is None or crop.size == 0:
            out[name] = ("", 0.0)
            continue
        result, _elapsed = engine(crop)
        if not result:
            out[name] = ("", 0.0)
            continue
        # 按 x 坐标排序(从左到右)
        def x_center(r):
            box = r[0]
            xs = [p[0] for p in box]
            return sum(xs) / len(xs)
        sorted_result = sorted(result, key=x_center)
        # 拼接所有文字
        text = " ".join(str(r[1]).strip() for r in sorted_result if str(r[1]).strip())
        conf = sum(float(r[2]) for r in sorted_result) / len(sorted_result)
        out[name] = (text, float(conf))
    return out
