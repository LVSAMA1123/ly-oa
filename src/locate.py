"""标签锚定字段提取:整图 OCR 一次,靠单据上印刷的 label 定位值.

为什么不用 template.json 比例坐标:
  - 编号行可能在表格上方,比例坐标够不到
  - 表格下边界检测不稳定,比例整体漂移
label 锚定对这两个结构性问题免疫。template.json 裁剪降级为 label 找不到时的兜底。
"""
from __future__ import annotations

import re

import numpy as np

from .ocr import get_engine
from .workshop import WorkshopProfile

# 保留旧版默认标签,供未传 profile 时回退
_DEFAULT_LABELS = ("编号", "车号", "物资", "毛重", "检毛", "皮重", "检皮", "净重")
_DEFAULT_BOUNDARIES = ("发货", "收货")


def _norm(s: str) -> str:
    return s.replace(" ", "").replace(":", "").replace("：", "")


def _norm_map(s: str) -> tuple[str, list[int]]:
    """规范化(去空格/冒号),同时保留每个保留字符在原文中的下标.

    用于从原文精确切出残余部分(保留冒号),如 "检毛时间09:34:12" → "09:34:12".
    """
    chars: list[str] = []
    idxs: list[int] = []
    for i, ch in enumerate(s):
        if ch in (" ", "\t", ":", "："):
            continue
        chars.append(ch)
        idxs.append(i)
    return "".join(chars), idxs


def _props(box) -> dict:
    xs = [p[0] for p in box]
    ys = [p[1] for p in box]
    return {
        "x0": min(xs), "x1": max(xs),
        "xc": (min(xs) + max(xs)) / 2.0,
        "yc": sum(ys) / len(ys), "h": max(ys) - min(ys),
    }


_TIME_TEXT_RE = re.compile(r"(20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}:\d{2})")
_TIME_ROW_RE = re.compile(r"(20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}|\d{2}:\d{2})")
_TIME_NOISE_CHARS = "编号车号毛重皮重净重检收发司磅打印材料"
_PLATE_LIKE_RE = re.compile(r"[A-Z]\d{4,5}[A-Z]?")


def _is_time_item(it: dict) -> bool:
    """识别小票右侧的检毛/检皮时间行框，作为 ROI 兜底的行锚点。"""
    t = it["text"]
    if any(ch in t for ch in _TIME_NOISE_CHARS):
        return False
    return bool(_TIME_TEXT_RE.search(t))


def roi_row_targets(roi: dict, anchors: list[dict], H: int) -> tuple[dict[str, float], float]:
    """按检毛/检皮时间行锚点与行距 h 计算各字段行中心的绝对 y。

    返回 ({字段名: 目标 y}, 行距 h)。anchors 按 y 升序排列（检毛在前、检皮在后）。
    """
    default_h = H * float(roi.get("default_row_h", 0.05))
    if anchors:
        ys = sorted(float(a["yc"]) for a in anchors[:2])
        h = (ys[1] - ys[0]) if len(ys) >= 2 and ys[1] > ys[0] else default_h
        h = max(h, 1.0)
        base_y = ys[0]
    else:
        h = max(default_h, 1.0)
        base_y = H * 0.5
    targets: dict[str, float] = {}
    for name, spec in (roi.get("rows") or {}).items():
        idx = int(spec.get("anchor", 0))
        ay = sorted(float(a["yc"]) for a in anchors[:2])[idx] if idx < len(anchors) else base_y
        targets[name] = ay + float(spec.get("offset", 0.0)) * h
    return targets, h


def _roi_candidate_score(field: str, text: str) -> int:
    """同一步带内多个 OCR 框的结构匹配度：2=强匹配，1=弱匹配，0=排除。"""
    if not text:
        return 0
    if field in ("毛重", "皮重", "净重"):
        m = re.search(r"\d{5}", text.replace(",", ""))
        if m and 15000 <= int(m.group()) <= 55000:
            return 2
        return 1 if re.search(r"\d{4,6}", text) else 0
    if field == "车号":
        return 2 if _PLATE_LIKE_RE.search(text.upper().replace(" ", "")) else (
            1 if re.search(r"\d{4,}", text) else 0)
    return 0


def _roi_fallback_extract(items: list[dict], out: dict,
                          profile: WorkshopProfile, H: int, W: int) -> None:
    """标签漏检时，按车间专属 ROI 行网格从左侧数值列补齐缺失字段。"""
    roi = getattr(profile, "roi_fallback", None)
    if not roi or roi.get("mode") != "row_grid":
        return
    anchors = sorted((it for it in items if _is_time_item(it)), key=lambda it: it["yc"])
    if not anchors:
        return
    targets, h = roi_row_targets(roi, anchors, H)
    band = float(roi.get("band_h", 0.85)) * h
    x0r, x1r = roi.get("x_range", [0.16, 0.44])
    for name, target_y in targets.items():
        if out.get(name, ("", 0.0))[0].strip():
            continue
        cands: list[tuple[int, float, str]] = []
        for it in items:
            text = it["text"].strip()
            if not text or abs(it["yc"] - target_y) > band:
                continue
            if not (x0r * W <= it["xc"] <= x1r * W):
                continue
            sc = _roi_candidate_score(name, text)
            if sc > 0:
                cands.append((sc, float(it["conf"]), text))
        if cands:
            cands.sort(key=lambda t: (t[0], t[1]), reverse=True)
            out[name] = (cands[0][2], cands[0][1])


def _time_row_fallback(img: np.ndarray, items: list[dict], out: dict,
                       profile: WorkshopProfile) -> None:
    """小字时间行整图漏检时，按锚点行距裁出单行细条单独识别。

    整图检测器对过磅单底部的「毛重时间/皮重时间」小字容易整体漏检，
    但把单行裁成细条后检测+识别可稳定召回（见 workshops/六车间.json）。
    """
    cfg = getattr(profile, "time_row_fallback", None)
    if not cfg or cfg.get("mode") != "line_strip":
        return
    rows = cfg.get("rows") or {}
    if all(out.get(name, ("", 0.0))[0].strip() for name in rows):
        return
    anchors = []
    for label in cfg.get("anchor_labels") or ("发货", "收货"):
        cands = [it for it in items if label in it["norm"]]
        if cands:
            anchors.append(min(cands, key=lambda it: it["yc"]))
    anchors.sort(key=lambda it: it["yc"])
    if len(anchors) < 2:
        return
    h = anchors[1]["yc"] - anchors[0]["yc"]
    if h <= 1:
        return
    H, W = img.shape[:2]
    x0r, x1r = cfg.get("x_range", [0.10, 0.80])
    x0, x1 = max(0, int(x0r * W)), min(W, int(x1r * W))
    line_h = max(int(round(h * float(cfg.get("line_h_ratio", 1.0)))), 8)
    min_conf = float(cfg.get("min_conf", 0.55))
    eng = get_engine(getattr(profile, "ocr_box_thresh", 0.5))
    for name, spec in rows.items():
        if out.get(name, ("", 0.0))[0].strip():
            continue
        idx = int(spec.get("anchor", 0))
        if idx >= len(anchors):
            continue
        target_y = anchors[idx]["yc"] + float(spec.get("offset", 0.0)) * h
        y0 = max(0, int(round(target_y - line_h / 2)))
        y1 = min(H, y0 + line_h)
        if y1 - y0 < 8 or x1 <= x0:
            continue
        res, _ = eng(img[y0:y1, x0:x1])
        if not res:
            continue
        picked = [
            (float(c), str(t).strip())
            for _, t, c in sorted(res, key=lambda r: _props(r[0])["x0"])
            if float(c) >= min_conf and re.search(r"\d", str(t))
        ]
        if not picked:
            continue
        text = " ".join(t for _, t in picked)
        if not _TIME_ROW_RE.search(text):
            continue
        out[name] = (text, sum(c for c, _ in picked) / len(picked))


def extract_fields(img: np.ndarray,
                   profile: WorkshopProfile | None = None) -> dict[str, tuple[str, float]]:
    """整图 OCR → {标准字段名: (text, conf)}.

    若传入 workshop profile,则按该车间的标签别名与边界提取；否则回退默认标签。
    """
    engine = get_engine(getattr(profile, "ocr_box_thresh", 0.5))
    result, _ = engine(img)
    if not result:
        return {}
    items = []
    for box, text, conf in result:
        txt = str(text)
        it = {"text": txt, "norm": _norm(txt), "conf": float(conf)}
        it.update(_props(box))
        items.append(it)

    if profile is None:
        labels = {k: (k,) for k in _DEFAULT_LABELS}
        boundaries = _DEFAULT_BOUNDARIES
    else:
        labels = profile.aliases
        boundaries = tuple(profile.boundaries)

    # 每标准字段选一个 label 框:在所有别名中找规范化后含别名文本,且残余字符最少、conf 最高的
    label_items: dict[str, dict] = {}
    for std_name, alias_list in labels.items():
        cands: list[dict] = []
        for alias in alias_list:
            cands.extend(it for it in items if alias in it["norm"])
        if std_name not in ("检毛", "检皮"):
            # 「毛重时间」「皮重时间」含「毛重/皮重」子串，不能当重量字段的标签框
            cands = [it for it in cands if "时间" not in it["norm"]]
        if cands:
            def _residual_len(it: dict) -> int:
                norm = it["norm"]
                return min(
                    len(norm.replace(a, ""))
                    for a in alias_list if a in norm
                )
            cands.sort(key=lambda it: (_residual_len(it), -it["conf"]))
            label_items[std_name] = cands[0]

    # 边界 label 只用于右边界,不输出
    boundary_items: dict[str, dict] = {}
    for boundary in boundaries:
        cands = [it for it in items if boundary in it["norm"]]
        if cands:
            cands.sort(key=lambda it: (len(it["norm"].replace(boundary, "")), -it["conf"]))
            boundary_items[boundary] = cands[0]

    all_labels = {**label_items, **boundary_items}

    out: dict[str, tuple[str, float]] = {}
    for std_name in labels.keys():
        li = label_items.get(std_name)
        if li is None:
            continue
        band = max(li["h"], 1.0)
        # 值的左界:OCR 框常与 label 框轻微重叠,按 label 高度回退 0.8 容忍重叠
        x_left = li["x1"] - 0.8 * li["h"]
        same_row = [it for it in items if abs(it["yc"] - li["yc"]) <= band]
        # 右侧同行最近的下一个 label(含边界) = 值的右边界,防止吞掉隔壁列
        right_labels = [
            l for n, l in all_labels.items()
            if n != std_name and l in same_row and l["x0"] > x_left
        ]
        x_right = min((l["x0"] for l in right_labels), default=float("inf"))
        right_ids = {id(l) for l in right_labels}
        vals = [
            it for it in same_row
            if it is not li and id(it) not in right_ids
            and it["x0"] > x_left and it["x1"] <= x_right + 5
        ]
        vals.sort(key=lambda it: it["x0"])
        parts = []
        # label 框自身可能吞了值,如 "毛重48560" → 残余 "48560";
        # 用原文映射切残余,保留冒号,如 "检毛时间09:34:12" → "09:34:12"
        norm_text, idx_map = _norm_map(li["text"])
        matched_alias = next((a for a in labels[std_name] if a in norm_text), "")
        remainder = ""
        if matched_alias:
            end = idx_map[norm_text.find(matched_alias) + len(matched_alias) - 1] + 1
            remainder = li["text"][end:].strip(" \t:：")
        if remainder:
            parts.append(remainder)
        parts.extend(v["text"] for v in vals)
        text = " ".join(parts)
        conf = sum(v["conf"] for v in vals) / len(vals) if vals else li["conf"]
        out[std_name] = (text, float(conf))

    # 印章/光照导致标签漏检时，用车间专属 ROI 行网格补齐左侧数值列
    _roi_fallback_extract(items, out, profile, img.shape[0], img.shape[1])
    # 小字时间行整图漏检时，按锚点行距裁单行细条补回检毛/检皮
    _time_row_fallback(img, items, out, profile)
    return out
