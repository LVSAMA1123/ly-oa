"""字段校验:把 OCR 原始文本解析为标准格式,失败的字段标黄."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time

from .workshop import WorkshopProfile


@dataclass
class Record:
    """识别出的一条收料单记录,字段缺失时为 None."""

    编号: str | None = None
    装车日期: datetime | None = None  # 装车日期 + 装车时间合在一起
    货品名称: str | None = None
    车牌号: str | None = None
    司机姓名: str | None = None
    皮重_吨: float | None = None
    毛重_吨: float | None = None
    净重_吨: float | None = None
    检毛时间: datetime | None = None
    检皮时间: datetime | None = None
    备注: str | None = None


@dataclass
class ParseResult:
    record: Record
    warnings: list[str] = field(default_factory=list)
    low_conf_fields: list[str] = field(default_factory=list)
    # 黄色填充标记:{列字母: 原因},例如 {"A": "编号格式不对"}
    yellow_marks: dict[str, str] = field(default_factory=dict)
    # 本次识别的原始字段文本(供跨角度择优合并用),不影响校验结果
    raw_fields: dict[str, tuple[str, float]] | None = None


# Excel 列字母
COL_序号 = "A"
COL_装车日期 = "B"
COL_装车时间 = "C"
COL_货品 = "D"
COL_车牌 = "E"
COL_司机 = "F"
COL_皮重 = "G"
COL_毛重 = "H"
COL_净重 = "I"
COL_备注 = "J"


# 物资名(印章盖住的部分)统一映射;用户已确认货品名称固定为石膏废渣
MATERIAL_MAP = {
    "石渣": "石膏废渣",
    "石膏": "石膏废渣",
    "渣石膏": "石膏废渣",
    "石膏废渣": "石膏废渣",
    "": "石膏废渣",  # 印章全盖时 OCR 识别为空的兜底
}


def _norm_num(s: str) -> int | None:
    """把 OCR 出来的数字字符串标准化.优先取最长数字串(因为可能含 label 干扰)."""
    if not s:
        return None
    s = s.replace(",", "").replace("O", "0").replace("o", "0")
    # 去掉常见中文 label 干扰字符后再找数字
    for ch in "毛重皮净检录编号车号物资kg吨":
        s = s.replace(ch, "")
    # 找所有数字串,取最长的
    nums = re.findall(r"\d+", s)
    if not nums:
        return None
    nums.sort(key=lambda x: -len(x))
    return int(nums[0])


def _normalize_time_sep(s: str) -> str:
    """统一 OCR 常见全角时间分隔符，避免时间被误判为无法解析。"""
    return (s.replace("：", ":").replace("﹕", ":").replace("∶", ":")
             .replace("。", "."))


def _parse_dt(s: str) -> datetime | None:
    """从可能含 label 的字符串里解析完整日期时间."""
    if not s:
        return None
    s = _normalize_time_sep(s.strip())
    # 修复 "日期时间" 连写: 2026-12-2908:42:47 / 2026-12-291729:46 → 加空格
    s = re.sub(r"(20\d{2}[-/.]\d{1,2}[-/.]\d{1,2})(?=\d{2})", r"\1 ", s)
    # 修复时间部分漏冒号: 15:4755 / 1729:46
    s = re.sub(r"(?<!\d)(\d{2}):(\d{2})(\d{2})(?!\d)", r"\1:\2:\3", s)
    s = re.sub(r"(?<!\d)(\d{2})(\d{2}):(\d{2})(?!\d)", r"\1:\2:\3", s)
    # 先修复 OCR 常见的 "日期时间" 连写: 2026-08-1209:05:04 -> 2026-08-12 09:05:04
    s = re.sub(r"(\d{4}-\d{2}-\d{2})(\d{2}:\d{2}:\d{2})", r"\1 \2", s)
    s = re.sub(r"(\d{4}-\d{2}-\d{2})(\d{2}:\d{2})", r"\1 \2", s)
    s = re.sub(r"(\d{4}/\d{2}/\d{2})(\d{2}:\d{2}:\d{2})", r"\1 \2", s)
    s = re.sub(r"(\d{4}/\d{2}/\d{2})(\d{2}:\d{2})", r"\1 \2", s)
    s = re.sub(r"(\d{4}\d{2}\d{2})(\d{2}:\d{2}:\d{2})", r"\1 \2", s)
    # 无分隔符完整时间戳: 20260812093412 / 20260812 093412
    m = re.search(r"(20\d{2})(\d{2})(\d{2})[ T]*(\d{2})(\d{2})(\d{2})(?!\d)", s)
    if m:
        try:
            return datetime(*(int(g) for g in m.groups()))
        except ValueError:
            pass
    m = re.search(r"(20\d{2})(\d{2})(\d{2})[ T]*(\d{2})(\d{2})(?!\d)", s)
    if m:
        try:
            y, mo, dd, hh, mi = (int(g) for g in m.groups())
            return datetime(y, mo, dd, hh, mi, 0)
        except ValueError:
            pass
    # 优先:完整时间戳(日期在前或时间在前)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
                "%H:%M:%S %Y-%m-%d", "%H:%M %Y-%m-%d",
                "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    # 兜底:取所有数字串,首位必须是 4 位合理年份,避免把 29/1229 当成年份
    nums = re.findall(r"\d+", s)
    if len(nums) >= 6 and len(nums[0]) == 4 and 2000 <= int(nums[0]) <= 2100:
        yy, mo, dd, hh, mi, ss = nums[:6]
        try:
            return datetime(int(yy), int(mo), int(dd), int(hh), int(mi), int(ss))
        except (ValueError, TypeError):
            pass
    if len(nums) >= 5 and len(nums[0]) == 4 and 2000 <= int(nums[0]) <= 2100:
        yy, mo, dd, hh, mi = nums[:5]
        try:
            return datetime(int(yy), int(mo), int(dd), int(hh), int(mi), 0)
        except (ValueError, TypeError):
            pass
    return None


def _parse_time_only(s: str) -> time | None:
    """从字符串里只解析时间部分(如 09:34:12).

    必须先剥离日期片段再找时间，否则全角冒号导致 _parse_dt 失败时，
    正则会把年份 '2026' 误读成 20:26 并静默覆盖正确的检皮时间。
    """
    if not s:
        return None
    s = _normalize_time_sep(s.strip())
    # 剥离 YYYY-MM-DD / YYYY/MM/DD / YYYYMMDD 等日期片段（含紧跟日期的连写时间）
    t = re.sub(r"20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}", " ", s)
    t = re.sub(r"20\d{2}\d{4}", " ", t)
    t = re.sub(r"\b20\d{2}\b", " ", t)
    t = re.sub(r"\d{8,}", " ", t)
    t = t.strip(" :.")
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            return datetime.strptime(t, fmt).time()
        except ValueError:
            continue
    # OCR/残余常丢冒号: 在剔除日期后的片段里找 HHMMSS / HHMM
    m = re.search(r"(?<!\d)(\d{2}):?(\d{2}):?(\d{2})(?!\d)", t)
    if m:
        try:
            return time(int(m[1]), int(m[2]), int(m[3]))
        except ValueError:
            pass
    m = re.search(r"(?<!\d)(\d{2}):?(\d{2})(?!\d)", t)
    if m:
        try:
            return time(int(m[1]), int(m[2]), 0)
        except ValueError:
            pass
    # 兜底:取数字串
    nums = re.findall(r"\d+", t)
    if len(nums) >= 3:
        try:
            return time(int(nums[0]), int(nums[1]), int(nums[2]))
        except (ValueError, TypeError):
            pass
    if len(nums) == 2:
        try:
            return time(int(nums[0]), int(nums[1]), 0)
        except (ValueError, TypeError):
            pass
    return None


def _parse_no(s: str) -> str | None:
    """编号: XMG + 8位日期 + 6位时间秒. 印章可能盖住尾几位或前缀,尽量兜底."""
    if not s:
        return None
    s = s.strip().upper().replace(" ", "")
    # 正常: XMG + 12-14 位数字(环保车间旧版过磅单)
    m = re.search(r"(XMG\d{12,14})", s)
    if m:
        return m.group(1)
    # 六车间新版「北方稀土冶炼过磅单」检斤号: SW + 8位日期 + 4位流水号
    m = re.search(r"(SW\d{12})", s)
    if m:
        return m.group(1)
    # 兜底:前缀被污渍/印章破坏,但后面跟着完整日期时间,如 "MG20260812155600" 或 "G20260812155600"
    m = re.search(r"([MX]?G?\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})", s)
    if m:
        g = m.group(0)
        # 确保看起来像编号:至少 14 位数字 + 可能的前缀残字
        if len(re.sub(r"[^0-9]", "", g)) >= 14:
            # 统一补成 XMG 前缀
            digits = re.sub(r"[^0-9]", "", g)
            return f"XMG{digits[:14]}"
    return None


# 「蒙」在印章/倾斜小票上的常见 OCR 误识首字；仅后缀严格符合蒙牌格式时才纠偏
_PLATE_FIRST_CONFUSIONS = "紫深家豪像康唐"


def _parse_plate(s: str) -> str | None:
    if not s:
        return None
    s = s.strip().upper().replace(" ", "")
    # 严格:蒙A12345D
    m = re.match(r"^蒙[A-Z]\d{5}[A-Z]$", s)
    if m:
        return s
    # 兜底1:常见完整格式
    m = re.search(r"(蒙[A-Z]\d{5}[A-Z])", s)
    if m:
        return m.group(1)
    # 兜底2:允许 4-5 位数字,如蒙A1234D、蒙A12345
    m = re.search(r"(蒙[A-Z]\d{4,5}[A-Z]?)", s)
    if m:
        return m.group(1)
    # 兜底3:「蒙」被误识为形近字(如 紫B15423D / 深B15852D),后缀严格匹配才归一
    for pat in (rf"([{_PLATE_FIRST_CONFUSIONS}][A-Z]\d{{5}}[A-Z])",
                rf"([{_PLATE_FIRST_CONFUSIONS}][A-Z]\d{{4,5}}[A-Z]?)"):
        m = re.search(pat, s)
        if m:
            return "蒙" + m.group(1)[1:]
    return None


def parse_and_check(
    raw: dict[str, tuple[str, float]],
    conf_threshold: float = 0.85,
    default_driver: str = "admin",
    profile: WorkshopProfile | None = None,
    target_date: date | None = None,
) -> ParseResult:
    """raw: {字段名: (text, conf)};返回 Record + warnings + 标黄标记.

    target_date: 从输入目录名解析出的日期,作为装车日期兜底."""
    if profile is None:
        profile = WorkshopProfile({})

    r = Record()
    w: list[str] = []
    yellow: dict[str, str] = {}
    pr_low_conf_fields: list[str] = []
    no_timestamp: datetime | None = None  # 编号 XMG+年月日时分秒 中的时间戳,用于时间兜底

    # 编号 → 备注(仅在需要编号的车间处理)
    if "编号" in profile.labels():
        no_text, no_conf = raw.get("编号", ("", 0.0))
        no = _parse_no(no_text) if profile.number_format != "none" else None
        if no is None:
            if no_text:
                w.append(f"编号格式异常: {no_text!r}")
            # 编号只是备注/溯源字段,不影响车号/时间/重量等业务数据。
            # 印章常盖住编号行,不再因它标黄整行(只记 warning 便于排查)。
        else:
            m = re.match(r"^XMG(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})$", no)
            if m:
                yy, mo, dd, hh, mi, ss = m.groups()
                try:
                    no_timestamp = datetime(int(yy), int(mo), int(dd),
                                            int(hh), int(mi), int(ss))
                except (ValueError, TypeError):
                    w.append(f"编号日期非法: {no}")
            r.备注 = no
        # 编号完整匹配 = 结构自证正确,低置信多为印章碎片拖低,不再标黄
        # (编号低置信同样只记 warning,不触发人工核对)

    # 装车时间:固定优先从 检毛 取,取不到再用 检皮 兜底,与 date_field 解耦。
    # 真实性约束(杜绝"日期胡乱填上"):
    #   1) 完整日期必须与目录 target_date 一致,否则拒绝并标黄,不把跨日票据时间拼进当日;
    #   2) 检毛/检皮时间跨度 >4h 视为 OCR 串字段,不得静默选一个;
    #   3) 编号 XMG 时间戳兜底必须留 warning,便于日志追溯。
    MAX_CHECK_GAP_SEC = 4 * 3600
    time_cands: list[tuple[str, time, datetime | None, float, str]] = []
    for fld in ("检毛", "检皮"):
        txt, conf = raw.get(fld, ("", 0.0))
        if not txt:
            continue
        dt = _parse_dt(txt)
        if dt is not None:
            if target_date is not None and dt.date() != target_date:
                w.append(f"{fld}日期({dt.date()})与目录日期({target_date})不符,已忽略")
                yellow[COL_装车时间] = f"{fld}日期与目录不符"
                continue
            time_cands.append((fld, dt.time(), dt, conf, txt))
            continue
        # 只有时间(如 09:34:12)时也接受,后续与其他候选做自洽校验
        t_only = _parse_time_only(txt)
        if t_only is not None:
            time_cands.append((fld, t_only, None, conf, txt))

    def _cand_dt(cand: tuple) -> datetime:
        return cand[2] if cand[2] is not None else datetime.combine(
            target_date or date.today(), cand[1])

    chosen = None
    time_conflict = False
    if time_cands:
        ordered = sorted(time_cands, key=lambda c: (0 if c[0] == "检毛" else 1, c[2] is None))
        chosen = ordered[0]
        for other in ordered[1:]:
            if abs((_cand_dt(chosen) - _cand_dt(other)).total_seconds()) > MAX_CHECK_GAP_SEC:
                if other[2] is not None and chosen[2] is None:
                    w.append(f"{chosen[0]}时间({chosen[4]!r})与{other[0]}时间冲突,"
                             f"采用带完整日期的{other[0]}")
                    chosen = other
                else:
                    w.append(f"检毛/检皮时间冲突: {chosen[0]}={chosen[4]!r} "
                             f"vs {other[0]}={other[4]!r}")
                    yellow[COL_装车时间] = "检毛/检皮时间冲突,需人工核对"
                    chosen = None
                    time_conflict = True
                    break

    record_time = chosen[1] if chosen else time.min
    parsed_full_dt = chosen[2] if chosen else None
    time_conf = chosen[3] if chosen else 0.0
    time_field_used = chosen[0] if chosen else ""
    time_parsed_from = chosen[4] if chosen else ""

    # 兜底:检毛/检皮都没解析出可信时间时,用编号 XMG+年月日时分秒 中的完整时间戳
    if chosen is None and no_timestamp is not None and not time_conflict:
        if target_date is not None and no_timestamp.date() != target_date:
            w.append(f"编号日期({no_timestamp.date()})与目录日期({target_date})不符,已忽略")
        else:
            record_time = no_timestamp.time()
            parsed_full_dt = no_timestamp
            time_field_used = "编号"
            time_parsed_from = r.备注 or ""
            time_conf = raw.get("编号", ("", 0.0))[1]
            w.append(f"装车时间取自编号时间戳(打印时间): {r.备注}")

    # 装车日期:优先用 target_date(输入目录日期);无 target_date 时从时间字段的完整日期推导
    if target_date is not None:
        r.装车日期 = datetime.combine(target_date, record_time)
        if time_field_used == "":
            yellow[COL_装车时间] = "装车时间未识别,日期按文件夹"
    elif parsed_full_dt is not None:
        r.装车日期 = parsed_full_dt
    else:
        r.装车日期 = datetime.combine(date.today(), record_time)
        yellow[COL_装车时间] = "仅识别到时间,日期按今天"

    # 时间能解析出合法格式即为结构自证,仅置信度极低(<0.50)才因低置信标黄
    if time_field_used and time_conf < min(conf_threshold, 0.50):
        yellow[COL_装车时间] = f"{time_field_used}低置信({time_conf:.2f})"
        pr_low_conf_fields.append(time_field_used)

    # 检皮时间
    jp_text, jp_conf = raw.get("检皮", ("", 0.0))
    jp = _parse_dt(jp_text)
    if jp is None:
        if jp_text:
            w.append(f"检皮时间解析失败: {jp_text!r}")
    elif target_date is not None and jp.date() != target_date:
        w.append(f"检皮日期({jp.date()})与目录日期({target_date})不符,已忽略")
    else:
        r.检皮时间 = jp
    if jp_conf < conf_threshold and jp_text:
        pr_low_conf_fields.append("检皮")

    # 物资
    mz_text, mz_conf = raw.get("物资", ("", 0.0))
    mz_clean = mz_text.replace("(", "").replace(")", "").replace("（", "").replace("）", "").strip()
    r.货品名称 = MATERIAL_MAP.get(mz_clean, None)
    if r.货品名称 is None:
        r.货品名称 = "石膏废渣"  # 兜底
        if mz_text and mz_clean not in MATERIAL_MAP:
            w.append(f"物资字段未知: {mz_text!r},按'石膏废渣'填")
    # 物资固定填"石膏废渣",不依赖 OCR,无需低置信标黄

    # 车牌
    cp_text, cp_conf = raw.get("车号", ("", 0.0))
    cp = _parse_plate(cp_text)
    if cp is None:
        if cp_text:
            w.append(f"车牌号格式异常: {cp_text!r}")
        yellow[COL_车牌] = "车牌未识别"
    else:
        r.车牌号 = cp
    # _parse_plate 已做格式校验(结构自证),仅置信度极低时标黄
    if cp_conf < min(conf_threshold, 0.50) and cp_text:
        yellow[COL_车牌] = f"车牌低置信({cp_conf:.2f})"
        pr_low_conf_fields.append("车号")

    # 司机姓名(源单无,固定填)
    r.司机姓名 = default_driver

    # 毛/皮/净重: OCR 出来是 kg 整数,转吨。
    # 三者若相互印证(净重≈毛-皮),说明识别正确,不再因 0.7~0.85 的 OCR 置信度整表标黄;
    # 仅在置信度极低(<0.50)或解析失败/数值矛盾时标黄。
    # 注意:一致性校验必须放在字段赋值之后(旧版顺序颠倒导致校验恒不生效)。
    WEIGHT_MIN, WEIGHT_MAX = 15000, 55000  # kg, 合理重量区间 15~55 吨
    low_conf_limit = min(conf_threshold, 0.50)
    weight_src = [
        ("毛重", "毛重_吨", COL_毛重),
        ("皮重", "皮重_吨", COL_皮重),
        ("净重", "净重_吨", COL_净重),
    ]
    for src, dst_field, col in weight_src:
        t, c = raw.get(src, ("", 0.0))
        n = _norm_num(t)
        if n is None:
            if t:
                w.append(f"{src}解析失败: {t!r}")
            yellow[col] = f"{src}未识别"
        elif not (WEIGHT_MIN <= n <= WEIGHT_MAX):
            # 兜底裁剪有时会把编号/无关小数字灌进重量列,静默写入 0.03 这类错值
            w.append(f"{src}数值异常: {n} kg, 已忽略")
            yellow[col] = f"{src}数值异常({n})"
        else:
            setattr(r, dst_field, n / 1000.0)

    # 重量互推:三者缺一且另两者在合理区间时,按 净重=毛重-皮重 补上
    def _sane(v):
        return v is not None and 15 <= v <= 55

    g, t, n = r.毛重_吨, r.皮重_吨, r.净重_吨
    if _sane(g) and _sane(t) and not _sane(n):
        r.净重_吨 = round(g - t, 2)
        yellow.pop(COL_净重, None)
        w.append("净重由 毛重-皮重 推算")
    elif _sane(g) and _sane(n) and not _sane(t):
        r.皮重_吨 = round(g - n, 2)
        yellow.pop(COL_皮重, None)
        w.append("皮重由 毛重-净重 推算")
    elif _sane(t) and _sane(n) and not _sane(g):
        r.毛重_吨 = round(t + n, 2)
        yellow.pop(COL_毛重, None)
        w.append("毛重由 皮重+净重 推算")

    # 单一离群值纠正：三项齐全但不自洽时，若仅有一种「两值推第三值」与读数冲突，
    # 说明那一项为 OCR 误读（如 18640 实为 21900+26740=48640），按另两项纠正。
    # 多种互推同时冲突时无法判定离群，保持标黄交人工核对。
    if all(_sane(v) for v in (g, t, n)) and abs((g - t) - n) > 0.05:
        fixes = []
        if _sane(t + n) and abs((t + n) - g) > 0.05:
            fixes.append(("毛重_吨", COL_毛重, round(t + n, 2), g, "毛重"))
        if _sane(g - n) and abs((g - n) - t) > 0.05:
            fixes.append(("皮重_吨", COL_皮重, round(g - n, 2), t, "皮重"))
        if _sane(g - t) and abs((g - t) - n) > 0.05:
            fixes.append(("净重_吨", COL_净重, round(g - t, 2), n, "净重"))
        if len(fixes) == 1:
            field_name, col, inferred, old, label = fixes[0]
            setattr(r, field_name, inferred)
            yellow.pop(col, None)
            w.append(f"{label}离群({old}t)按另两项纠正为 {inferred}t")
            if field_name == "毛重_吨":
                g = inferred
            elif field_name == "皮重_吨":
                t = inferred
            else:
                n = inferred

    # 一致性校验: 净重 ≈ 毛重 - 皮重(允许 50kg 误差)
    weights_ok = False
    if all(_sane(v) for v in (r.毛重_吨, r.皮重_吨, r.净重_吨)):
        expected = r.毛重_吨 - r.皮重_吨
        if abs(expected - r.净重_吨) > 0.05:
            w.append(f"净重 {r.净重_吨} 与 毛-皮={expected:.2f} 偏差大")
            yellow[COL_净重] = f"净重不匹配(差 {r.净重_吨 - expected:+.2f})"
        else:
            weights_ok = True

    # 低置信标黄:三者已相互印证时豁免
    for src, dst_field, col in weight_src:
        t, c = raw.get(src, ("", 0.0))
        if c < low_conf_limit and t and not weights_ok:
            yellow[col] = f"{src}低置信({c:.2f})"
            pr_low_conf_fields.append(src)

    return ParseResult(record=r, warnings=w, yellow_marks=yellow,
                       low_conf_fields=pr_low_conf_fields, raw_fields=dict(raw))


def make_failed_record(target_date: date, reason: str = "识别失败") -> ParseResult:
    """生成一张识别失败图片的空记录,所有数据列标黄,等待人工补录."""
    r = Record(
        装车日期=datetime.combine(target_date, time.min),
        货品名称="石膏废渣",
    )
    yellow = {
        COL_装车时间: reason,
        COL_车牌: reason,
        COL_皮重: reason,
        COL_毛重: reason,
        COL_净重: reason,
        COL_备注: reason,
    }
    return ParseResult(
        record=r,
        warnings=[reason],
        yellow_marks=yellow,
        low_conf_fields=[],
    )
