"""入口:纸质收料单照片 → 每日 Excel 日报.

三种模式:
  --auto              定时任务用:跑昨天,扫描 config.ini 所有 input_roots
  --day YYYY-MM-DD    手动补跑/复现:跑指定日期,同样扫描所有 input_roots
  --input <目录>      单目录调试,日期从目录名或 --date 解析

每个数据源(车间)单独生成一份 Excel,默认输出到该数据源日期目录下。
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time as dt_time, timedelta
from pathlib import Path

import numpy as np

from .config import Config
from .excel_io import create_daily_xlsx, date_to_filename
from .image_io import imread
from .locate import extract_fields
from .log import log_error, log_image, log_output, log_run
from .notify import notify
from .ocr import recognize_cells, recommended_workers, warmup_engines
from .preprocess import preprocess_image, rotate_image
from .template import crop_cells, load_template
from .validate import (
    COL_毛重,
    COL_皮重,
    COL_净重,
    COL_装车时间,
    ParseResult,
    Record,
    _norm_num,
    _parse_dt,
    _parse_no,
    _parse_plate,
    _parse_time_only,
    make_failed_record,
    parse_and_check,
)
from .workshop import WorkshopProfile, load_profile

IMG_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp"}


_DATE_DIR_PATTERNS = [
    # 2026年08月12日 / 2026年8月12日
    (re.compile(r"^(\d{4})年0?(\d{1,2})月0?(\d{1,2})日$"), "%Y年%m月%d日"),
    # 2026-08-12 / 2026.08.12 / 2026/08/12
    (re.compile(r"^(\d{4})[-./](\d{1,2})[-./](\d{1,2})$"), None),
    # 20260812
    (re.compile(r"^(\d{4})(\d{2})(\d{2})$"), None),
]


def _parse_dir_date(name: str) -> date | None:
    """从目录名解析日期,支持中文、-./、纯数字等多种格式."""
    for pat, _fmt in _DATE_DIR_PATTERNS:
        m = pat.match(name)
        if m:
            try:
                return date(int(m[1]), int(m[2]), int(m[3]))
            except ValueError:
                continue
    return None


def _workshop_name(src_dir: Path) -> str:
    """数据源日期目录的父目录名即为车间名,如 示例车间A / 示例车间B."""
    return src_dir.parent.name


def _score_result(pr: ParseResult) -> float:
    """给一次识别结果打分,用于在多个旋转方向中选最优."""
    r = pr.record
    score = 0.0
    if r.装车日期 is not None:
        score += 3
    if r.车牌号:
        score += 3
    if r.毛重_吨 is not None:
        score += 2
    if r.皮重_吨 is not None:
        score += 2
    if r.净重_吨 is not None:
        score += 2
    score -= len(pr.yellow_marks) * 0.5
    score -= len(pr.warnings) * 0.2
    return score


def _good_enough(pr: ParseResult) -> bool:
    """0° 结果足够完整且无误,无需再尝试其它旋转方向."""
    if pr is None:
        return False
    r = pr.record
    return (
        r.装车日期 is not None
        and r.车牌号
        and r.毛重_吨 is not None
        and r.皮重_吨 is not None
        and r.净重_吨 is not None
        and not pr.yellow_marks
        and not pr.warnings
    )


_FATAL_OCR_KEYWORDS = ("onnx", "model", "dll", "rapidocr", "no module named", "cuda")


def _is_fatal_ocr_error(exc: Exception) -> bool:
    """依赖/模型缺失等环境级错误必须快速失败,避免逐张重试并写出全空日报。"""
    if isinstance(exc, (ImportError, ModuleNotFoundError, FileNotFoundError)):
        return True
    msg = str(exc).lower()
    return any(k in msg for k in _FATAL_OCR_KEYWORDS)


def _try_orientation(base: np.ndarray, angle: int, cfg: Config,
                     template: dict, profile: WorkshopProfile,
                     target_date: date | None = None) -> ParseResult:
    """对已预处理(归一/去倾斜/增强)的基准图做指定角度识别。

    单图 OCR 异常返回带警告的空结果,不影响其它方向;
    依赖/模型缺失等环境级错误直接抛出,由入口记录崩溃摘要并停止批处理。
    """
    try:
        rot = rotate_image(base, angle)
        raw = extract_fields(rot, profile)
        labels = profile.labels()
        missing = [k for k in labels if not raw.get(k, ("", 0.0))[0]]
        # 六车间新版过磅单的 ROI 与全局 template.json 不符,禁用兜底裁剪以免污染结果
        if missing and getattr(profile, "use_template_fallback", True):
            cells = crop_cells(rot, template)
            for k, v in recognize_cells(
                    {k: cells[k] for k in missing if k in cells},
                    box_thresh=getattr(profile, "ocr_box_thresh", 0.5)).items():
                if v[0]:
                    raw.setdefault(k, v)
        return parse_and_check(raw, cfg.confidence_threshold,
                               cfg.default_driver_name, profile=profile,
                               target_date=target_date)
    except Exception as e:
        if _is_fatal_ocr_error(e):
            raise
        return ParseResult(record=Record(),
                           warnings=[f"{angle}度OCR异常({type(e).__name__}): {e}"],
                           yellow_marks={})


def _finalize(image_path: Path, best_pr: ParseResult, best_angle: int,
              target_date: date | None, cfg: Config) -> ParseResult:
    """方向选定后的公共收尾:日期兜底 + 打印结果."""
    rec = best_pr.record
    if rec.装车日期 is None and target_date is not None:
        rec.装车日期 = datetime.combine(target_date, dt_time.min)
        best_pr.yellow_marks.setdefault(COL_装车时间, "日期未识别,按文件夹兜底")

    angle_hint = f"[旋转{best_angle}度] " if best_angle != 0 else ""
    print(f"  {angle_hint}{image_path.name}: 日期={rec.装车日期.date()} "
          f"车牌={rec.车牌号 or '?'} 毛={rec.毛重_吨}t 皮={rec.皮重_吨}t 净={rec.净重_吨}t")
    for w in best_pr.warnings:
        print(f"    WARN: {w}")
    return best_pr


def _yellow_detail(yellow_marks: dict[str, str]) -> str:
    """把标黄列与原因拼成可读明细，写入 YELLOW 日志便于直接定位问题字段。"""
    return "; ".join(f"{col}:{why}" for col, why in yellow_marks.items())


_WEIGHT_KEYS = ("毛重", "皮重", "净重")
_WEIGHT_COLS = {"毛重": COL_毛重, "皮重": COL_皮重, "净重": COL_净重}
_CHECK_TO_WEIGHT = {"检毛": "毛重", "检皮": "皮重"}


def _is_kg_weight(text: str) -> bool:
    n = _norm_num(text)
    return n is not None and 15000 <= n <= 55000


def _field_trustworthy(field: str, text: str, conf: float) -> bool:
    """判断某字段的 OCR 候选是否可信(能解析 + 数值/格式在合理范围).

    用于跨角度择优:只有可信候选才允许补进最优角度的结果,避免把别的
    方向读到的印章碎片、隔壁单元格文字当成有效值。
    旋转 180° 后环保车间小票的「检毛/检皮」标签右侧对应 kg 重量而非时间，
    因此这两个字段同时接受合法时间或 15~55 吨的 kg 整数。
    """
    if not text or conf < 0.45:
        return False
    if field in _WEIGHT_KEYS:
        return _is_kg_weight(text)
    if field in ("检毛", "检皮"):
        return bool(_parse_dt(text) or _parse_time_only(text) or _is_kg_weight(text))
    if field == "车号":
        return bool(_parse_plate(text))
    if field == "编号":
        return bool(_parse_no(text))
    return True


def _merge_orientation_fields(best_pr: ParseResult,
                              angle_results: list[ParseResult],
                              cfg: Config, profile: WorkshopProfile,
                              target_date: date | None) -> ParseResult:
    """以最优角度为底,用其它角度的可信候选补齐缺失/不合理字段,再重新校验.

    只补「当前角度没有或不合理」的字段；「检毛/检皮」读到的 kg 重量映射为
    「毛重/皮重」候选，且重量候选需通过一致性筛选，避免旋转错位的数字写入日报。
    """
    raw = dict(best_pr.raw_fields or {})
    if not raw:
        return best_pr
    cands: dict[str, list[tuple[str, float]]] = {}
    for pr in angle_results:
        for k, v in (pr.raw_fields or {}).items():
            if not _field_trustworthy(k, v[0], v[1]):
                continue
            mapped = _CHECK_TO_WEIGHT.get(k)
            if mapped and _is_kg_weight(v[0]):
                # 旋转后「检毛/检皮」读到的是重量，映射到对应重量字段而不污染时间字段
                cands.setdefault(mapped, []).append(v)
            else:
                cands.setdefault(k, []).append(v)

    need: dict[str, list[tuple[str, float]]] = {}
    for k, vs in cands.items():
        cur = raw.get(k, ("", 0.0))
        if _field_trustworthy(k, cur[0], cur[1]):
            continue
        seen: set[str] = set()
        uniq: list[tuple[str, float]] = []
        for v in sorted(vs, key=lambda x: -x[1]):
            if v[0] not in seen:
                seen.add(v[0])
                uniq.append(v)
        need[k] = uniq[:3]
    if not need:
        return best_pr

    # 非重量字段沿用最高置信度补齐
    trial = dict(raw)
    for k, vs in need.items():
        if k not in _WEIGHT_KEYS:
            trial[k] = vs[0]

    def _sane_t(v) -> bool:
        return v is not None and 15 <= v <= 55

    def _weights_consistent(pr: ParseResult) -> bool:
        """三项重量须自洽，或仅缺一项且另两项能互推出合法值，防止错位数字写入。"""
        g, t, n = pr.record.毛重_吨, pr.record.皮重_吨, pr.record.净重_吨
        if sum(_sane_t(v) for v in (g, t, n)) < 2:
            return False
        if all(_sane_t(v) for v in (g, t, n)):
            return abs((g - t) - n) <= 0.05
        if _sane_t(g) and _sane_t(t):
            return _sane_t(g - t)
        if _sane_t(g) and _sane_t(n):
            return _sane_t(g - n)
        return _sane_t(t + n)

    def _cand_key(pr: ParseResult) -> tuple:
        return (0 if _weights_consistent(pr) else -1,
                _score_result(pr), -len(pr.yellow_marks))

    base_ok = _weights_consistent(best_pr)
    w_need = {k: vs for k, vs in need.items() if k in _WEIGHT_KEYS}
    if not w_need:
        merged = parse_and_check(trial, cfg.confidence_threshold,
                                 cfg.default_driver_name, profile=profile,
                                 target_date=target_date)
        return merged if _cand_key(merged) > _cand_key(best_pr) else best_pr

    # 重量字段小范围枚举，优先选三项自洽且评分最高的组合
    combos = [dict(trial)]
    for k in _WEIGHT_KEYS:
        opts = w_need.get(k, [])
        if not opts:
            continue
        nxt = []
        for base in combos:
            for v in opts:
                c = dict(base)
                c[k] = v
                nxt.append(c)
        combos = nxt[:40]
    best = best_pr
    best_key = _cand_key(best_pr)
    for c in combos:
        merged = parse_and_check(c, cfg.confidence_threshold,
                                 cfg.default_driver_name, profile=profile,
                                 target_date=target_date)
        if not base_ok and not _weights_consistent(merged):
            # 基线本身没有可互证的两项重量时，只允许引入能自证的组合
            continue
        key = _cand_key(merged)
        if key > best_key:
            best_key, best = key, merged
    return best


def process_one(image_path: Path, cfg: Config, template: dict,
                profile: WorkshopProfile, target_date: date | None = None) -> ParseResult | None:
    """单张串行识别(调试/单图调用用);批量入口走 _run_batch 的并行两波."""
    img = imread(image_path)
    if img is None:
        log_image(cfg.log_file, image_path.name, "FAIL", "读图失败")
        return None

    base = preprocess_image(img)
    best_pr: ParseResult | None = None
    best_score = -1.0
    best_angle = 0
    for angle in (0, 90, 180, 270):
        pr = _try_orientation(base, angle, cfg, template, profile, target_date)
        score = _score_result(pr)
        if score > best_score:
            best_score = score
            best_pr = pr
            best_angle = angle
        # 优化 A:0° 已经完整无误,直接跳过其它方向
        if angle == 0 and _good_enough(pr):
            break

    if best_pr is None:
        log_image(cfg.log_file, image_path.name, "FAIL",
                  "0/90/180/270 度均无法识别")
        return None
    return _finalize(image_path, best_pr, best_angle, target_date, cfg)


def _find_date_dirs(cfg: Config, target: date) -> list[Path]:
    """在每个 input_root 下找目标日期目录(兼容多种日期格式)."""
    return sorted(
        d for root in cfg.input_roots if root.exists()
        for d in root.iterdir() if d.is_dir() and _parse_dir_date(d.name) == target
    )


def _n_workers(cfg: Config) -> int:
    """并行 OCR 线程数:取 config 值,并限制到 [1, CPU 核数] 区间."""
    want = max(1, int(getattr(cfg, "workers", 6) or 6))
    cpu = os.cpu_count() or 1
    nw = recommended_workers(want)
    if want > cpu:
        log_error(cfg.log_file, f"workers={want} 超过 CPU 核数 {cpu}，实际使用 {nw}")
    return nw


_PREPROCESS_BATCH = 24  # 单批驻留内存的预处理图像上限，控制大批量 OCR 内存峰值


def _process_chunk(chunk: list[Path], target_date: date, cfg: Config,
                   template: dict, profile: WorkshopProfile,
                   nw: int) -> list[tuple[Path, ParseResult | None]]:
    """处理一批图片:读图+预处理 → 两波并行 OCR → 择优合并。

    只保留本批预处理后的 ndarray;chunk 处理完即释放,避免全量图像常驻内存。
    """
    def _load_one(p: Path) -> np.ndarray | None:
        img = imread(p)
        return None if img is None else preprocess_image(img)

    nw = max(1, int(nw))
    # 单批内复用一个线程池，避免加载/0°/多角度各阶段反复起停线程
    executor = ThreadPoolExecutor(max_workers=nw) if nw > 1 else None
    loaded: dict[Path, np.ndarray | None] = {}
    first: dict[Path, ParseResult] = {}
    second: dict[Path, dict[int, ParseResult]] = {}
    try:
        # 读图 + 一次性预处理(尺寸归一/去倾斜/增强);并行摊薄大图解码与 Hough 耗时,
        # 并让内存里只保留归一化后的小图。读失败单独记日志。
        def _load_one(p: Path) -> np.ndarray | None:
            img = imread(p)
            return None if img is None else preprocess_image(img)

        if executor is not None:
            for p, img in zip(chunk, executor.map(_load_one, chunk)):
                loaded[p] = img
                if img is None:
                    log_image(cfg.log_file, p.name, "FAIL", "读图失败")
        else:
            for p in chunk:
                img = _load_one(p)
                loaded[p] = img
                if img is None:
                    log_image(cfg.log_file, p.name, "FAIL", "读图失败")

        ok_imgs = [p for p in chunk if loaded[p] is not None]

        # 第一波:所有图片 0°
        def _orient0(p: Path) -> tuple[Path, ParseResult]:
            return p, _try_orientation(loaded[p], 0, cfg, template, profile, target_date)

        if executor is not None and ok_imgs:
            for p, pr in executor.map(_orient0, ok_imgs):
                first[p] = pr
        else:
            for p in ok_imgs:
                first[p] = _orient0(p)[1]

        # 第二波:每张难图独立按 90 → 180 → 270 尝试,当前角度结果已完整无误即停止。
        # 不再按角度设置全局 barrier,单张慢图不会拖住同批其它图片。
        pending = [p for p in ok_imgs if not _good_enough(first[p])]

        def _orient_chain(p: Path) -> tuple[Path, dict[int, ParseResult]]:
            got: dict[int, ParseResult] = {}
            for ang in (90, 180, 270):
                pr = _try_orientation(loaded[p], ang, cfg, template, profile, target_date)
                got[ang] = pr
                if _good_enough(pr):
                    break
            return p, got

        if executor is not None and pending:
            for p, got in executor.map(_orient_chain, pending):
                second[p] = got
        else:
            for p in pending:
                _, got = _orient_chain(p)
                second[p] = got

        # 汇总:每张选最优方向 + 收尾(日期兜底/打印)
        results: list[tuple[Path, ParseResult | None]] = []
        for p in chunk:
            if loaded[p] is None:
                results.append((p, None))
                continue
            best_pr = first[p]
            best_angle = 0
            best_score = _score_result(best_pr)
            for ang, pr in second.get(p, {}).items():
                sc = _score_result(pr)
                if sc > best_score:
                    best_score, best_pr, best_angle = sc, pr, ang
            # 跨角度字段择优:补齐最优角度漏检的车牌/时间/重量(带合理性校验)
            best_pr = _merge_orientation_fields(
                best_pr, [first[p]] + list(second.get(p, {}).values()),
                cfg, profile, target_date)
            results.append((p, _finalize(p, best_pr, best_angle, target_date, cfg)))
    finally:
        if executor is not None:
            executor.shutdown(wait=True)
        loaded.clear()
        first.clear()
        second.clear()
    return results


def _run_batch(images: list[Path], target_date: date, cfg: Config,
               template: dict, out_path: Path,
               profile: WorkshopProfile,
               batch_size: int = _PREPROCESS_BATCH) -> tuple[int, int, int]:
    """分批两波并行识别 + 写日报.返回 (成功, 失败, 标黄行数).

    每批最多同时驻留 batch_size 张预处理图像,结果按输入顺序收集,
    排序/写 Excel 与原全量加载逻辑完全一致。
    """
    nw = _n_workers(cfg)
    size = max(1, int(batch_size))
    results: list[tuple[Path, ParseResult | None]] = []
    for start in range(0, len(images), size):
        chunk = images[start:start + size]
        results.extend(_process_chunk(chunk, target_date, cfg, template, profile, nw))

    rows: list[tuple[Record, dict[str, str], Path]] = []
    ok = fail = 0
    for img_path, pr in results:
        if pr is None:
            # 完全识别失败:写入一行空记录,备注带超链接,方便人工补录
            pr = make_failed_record(target_date, "识别失败")
            log_image(cfg.log_file, img_path.name, "FAIL",
                      "已写入空行,请点备注照片超链接核对")
            fail += 1
        else:
            for w in pr.warnings:
                if "OCR异常" in w:
                    log_error(cfg.log_file, f"{img_path.name}: {w}")
            if pr.yellow_marks:
                log_image(cfg.log_file, img_path.name, "YELLOW",
                          f"字段需人工核对[{_yellow_detail(pr.yellow_marks)}],"
                          "请点备注照片超链接查看原图")
            else:
                log_image(cfg.log_file, img_path.name, "OK",
                          f"车牌={pr.record.车牌号} 毛={pr.record.毛重_吨} "
                          f"皮={pr.record.皮重_吨} 净={pr.record.净重_吨}")
            ok += 1
        rows.append((pr.record, pr.yellow_marks, img_path))

    # 按装车时间升序排列(未识别出时间的排最后),yellows/照片跟着一起重排避免错位
    rows.sort(key=lambda t: (t[0].装车日期 is None,
                             t[0].装车日期 or datetime.combine(target_date, dt_time.min)))
    records = [r for r, _y, _p in rows]
    yellows = [y for _r, y, _p in rows]
    ordered_images = [p for _r, _y, p in rows]
    n_yellow = sum(1 for y in yellows if y)
    create_daily_xlsx(records, yellows, out_path, cfg.reference_xlsx,
                      image_paths=ordered_images, workshop_name=profile.name,
                      allowed_roots=[*cfg.input_roots, out_path.parent])
    return ok, fail, n_yellow


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="纸质收料单 → Excel 日报")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--auto", action="store_true", help="跑昨天(定时任务用)")
    mode.add_argument("--day", metavar="YYYY-MM-DD", help="跑指定日期(手动补跑)")
    mode.add_argument("--input", type=Path, help="单目录调试")
    parser.add_argument("--date", help="仅配合 --input:覆盖目录名日期解析")
    parser.add_argument("--output-dir", type=Path, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--no-notify", action="store_true",
                        help="不发送 Windows 完成通知(供 GUI 调用子进程时使用)")
    args = parser.parse_args(argv)

    cfg = Config.load()
    template = load_template(cfg.template_path)

    # 确定模式、目标日期、源目录
    if args.input:
        run_mode = "input"
        if not args.input.exists():
            print(f"输入目录不存在: {args.input}")
            return 1
        if args.date:
            target_date = datetime.strptime(args.date, "%Y-%m-%d").date()
        else:
            target_date = _parse_dir_date(args.input.name)
            if target_date is None:
                print(f"目录名格式无法解析: {args.input.name} "
                      f"(期望形如 2026年8月11日、2026-08-11、2026.08.11)")
                return 1
        src_dirs = [args.input]
    else:
        run_mode = "auto" if args.auto else "day"
        target_date = (date.today() - timedelta(days=1)) if args.auto \
            else datetime.strptime(args.day, "%Y-%m-%d").date()
        src_dirs = _find_date_dirs(cfg, target_date)
        if not src_dirs:
            print(f"{target_date} 无任何源目录({';'.join(str(r) for r in cfg.input_roots)})")
            log_run(cfg.log_file, run_mode, str(target_date), "-", status="无输入")
            return 0

    # 按目标日期生成日志文件
    cfg.log_file = cfg.log_dir / f"ly-oa_{target_date:%Y%m%d}.log"
    cfg.log_file.parent.mkdir(parents=True, exist_ok=True)

    # 启动预热默认阈值会话,避免并行 OCR 首次调用竞态创建多个 ONNX 会话
    warmup_engines()

    total_ok = total_fail = total_yellow = 0
    processed = 0
    for src_dir in src_dirs:
        profile = load_profile(_workshop_name(src_dir))
        images = sorted(
            f for f in src_dir.iterdir()
            if f.suffix.lower() in IMG_SUFFIXES
        )
        if not images:
            print(f"无图片: {src_dir}")
            continue
        processed += 1

        out_dir = args.output_dir or src_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / date_to_filename(
            datetime.combine(target_date, datetime.min.time()), profile.name)

        print(f"\n[{profile.name}] 输入 {len(images)} 张,目标日期 {target_date},"
              f"输出 {out_path}")

        ok, fail, n_yellow = _run_batch(images, target_date, cfg, template, out_path, profile)
        total_ok += ok
        total_fail += fail
        total_yellow += n_yellow
        log_output(cfg.log_file, str(out_path))

    if processed == 0:
        print(f"无图片: {';'.join(str(d) for d in src_dirs)}")
        log_run(cfg.log_file, run_mode, str(target_date), src_dirs, n_img=0, status="无输入")
        return 0

    summary = f"成功 {total_ok} / 失败 {total_fail} / 标黄 {total_yellow}"
    print(f"\n总计: {summary}")
    log_run(cfg.log_file, run_mode, str(target_date), src_dirs,
            total_ok + total_fail, total_ok, total_fail, total_yellow,
            "-", status="完成")
    # 完成时发送 Windows 通知;--no-notify 时跳过(避免 GUI 调用子进程时重复通知)
    if not args.no_notify:
        notify(f"ly-OA {target_date} 完成", summary, duration="long")
    return 0 if total_fail == 0 and total_yellow == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
