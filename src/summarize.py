"""汇总:读取各数据源目录下的日报 xlsx,按日期统计车数与总净重,输出到统计模板.

日报表结构(参考模板):
    B 列装车日期,C 列装车时间,...,I 列净重(吨);第 3 行起为数据;
    最后一行是合计行(A 列「合计」,或 B 列「N条记录」,或 I 列 SUM 公式)。

统计模板结构(稀土冶炼厂石膏统计):
    第 1-2 行标题(合并);第 3 行表头;第 4 行起为数据;最后一行为「合计」。
    列:A 序号 / B 日期 / C 货品名称 / D 发出车数 / E 发出重量(吨)
       / F 收到车数 / G 收到重量(吨) / H 合计车数 / I 合计重量
    明细行 H=D+F,I=E+G;合计行 H=H列合计,I=I列合计。
"""
from __future__ import annotations

import calendar
import re
from copy import copy
from datetime import date, datetime, timedelta
from pathlib import Path

from openpyxl import load_workbook

from .excel_io import _atomic_copy_and_edit
from .safe_io import safe_cell_value

_DAY_FILE_RE = re.compile(r"日统计表\D*(\d+)")
_DATE_DIR_RE = re.compile(r"^(\d{4})[年\-./]0?(\d{1,2})[月\-./]0?(\d{1,2})日?$")
_TITLE_RANGE_RE = re.compile(r"[（(][\d.\-]+[至到~\-][\d.\-]+[）)]")

_TOTAL_MARK = "合计"
_FALLBACK_HEADER_ROW = 3


def _day_from_name(xlsx_path: Path) -> date | None:
    """确定日报对应日期:优先用所在日期目录,其次用文件名里的 MMDD."""
    dm = _DATE_DIR_RE.match(xlsx_path.parent.name)
    if dm:
        try:
            return date(int(dm.group(1)), int(dm.group(2)), int(dm.group(3)))
        except ValueError:
            pass
    m = _DAY_FILE_RE.search(xlsx_path.name)
    if not m:
        return None
    digits = m.group(1)
    if len(digits) < 4:
        return None
    mmdd = digits[-4:]
    try:
        return date(date.today().year, int(mmdd[:2]), int(mmdd[2:]))
    except ValueError:
        return None


def _read_daily(xlsx_path: Path) -> tuple[int, float]:
    """读取一份日报,返回 (车数, 总净重吨).

    只统计表内真实数据行:需 A 列为序号(数字) / B 列为日期 / I 列为数值 之一。
    合计行 (A 列含「合计」,或 B 列含「条记录」,或 I 列是 SUM 公式) 一律跳过,
    避免把合计行当成一车.
    """
    wb = load_workbook(xlsx_path, data_only=False)
    ws = wb.active
    count = 0
    total_net = 0.0
    for r in range(3, ws.max_row + 1):
        a = ws.cell(row=r, column=1).value
        b = ws.cell(row=r, column=2).value
        i = ws.cell(row=r, column=9).value
        # 合计行识别(兼容 A 列「合计」、B 列「N条记录」、I 列 SUM 公式)
        if isinstance(a, str) and _TOTAL_MARK in a:
            break
        if isinstance(b, str) and "条记录" in b:
            break
        if isinstance(i, str) and i.startswith("="):
            break
        # 只认可有真实数据的数据行
        if isinstance(a, (int, float)) or isinstance(b, (datetime, date)) or isinstance(i, (int, float)):
            count += 1
            if isinstance(i, (int, float)):
                total_net += float(i)
    wb.close()
    return count, round(total_net, 2)


def _collect(input_roots: list[Path]) -> list[tuple[str, date, int, float]]:
    """扫描所有数据源,返回 [(车间名, 日期, 车数, 总净重), ...].

    同一天同一车间若有多份日报(改名/重复生成),优先取文件名以车间名开头的,
    其次取修改时间最新的一份,避免重复累加.
    """
    # 先按 (车间, 日期) 选出唯一候选日报，再只读选中的文件，
    # 避免同日多份重复日报都被 load_workbook 解析后丢弃。
    best: dict[tuple[str, date], tuple[tuple[int, float], Path]] = {}
    seen: set[Path] = set()
    for root in input_roots:
        if not root.exists():
            continue
        for xlsx in sorted(root.rglob("*日统计表*.xlsx")):
            if xlsx.name.startswith("~$") or ".bak." in xlsx.name or xlsx in seen:
                continue
            seen.add(xlsx)
            day = _day_from_name(xlsx)
            if day is None:
                continue
            key = (root.name, day)
            rank = (1 if xlsx.name.startswith(root.name) else 0, xlsx.stat().st_mtime)
            old = best.get(key)
            if old is None or rank > old[0]:
                best[key] = (rank, xlsx)
    out: list[tuple[str, date, int, float]] = []
    for (name, day), (_, path) in best.items():
        count, total_net = _read_daily(path)
        out.append((name, day, count, total_net))
    return out


def _find_header_row(ws, limit: int = 20) -> int | None:
    for r in range(1, min(ws.max_row, limit) + 1):
        a = ws.cell(row=r, column=1).value
        if isinstance(a, str) and "序号" in a.replace(" ", ""):
            return r
    return None


def _find_total_row(ws, data_start: int) -> int | None:
    for r in range(data_start, ws.max_row + 1):
        a = ws.cell(row=r, column=1).value
        b = ws.cell(row=r, column=2).value
        i = ws.cell(row=r, column=9).value
        if isinstance(a, str) and _TOTAL_MARK in a:
            return r
        if isinstance(b, str) and "条记录" in b:
            return r
        if isinstance(i, str) and i.strip().startswith("=") and "SUM" in i.upper():
            return r
    return None


def _copy_cell_style(src, dst) -> None:
    if src.has_style:
        dst._style = copy(src._style)
    if src.number_format:
        dst.number_format = src.number_format


def _copy_row_style(ws, src_row: int, dst_row: int, ncols: int = 9) -> None:
    for c in range(1, ncols + 1):
        _copy_cell_style(ws.cell(row=src_row, column=c), ws.cell(row=dst_row, column=c))
    h = ws.row_dimensions[src_row].height
    if h:
        ws.row_dimensions[dst_row].height = h


def summary_filename(start: date, end: date) -> str:
    """汇总表文件名:整月用「x月统计(总)」,否则「x月x日-x月x日统计」."""
    last_day = calendar.monthrange(start.year, start.month)[1]
    full_month = (
        start.day == 1
        and end.year == start.year
        and end.month == start.month
        and end.day == last_day
    )
    if full_month:
        return f"稀土冶炼厂石膏{start.month}月统计（总）.xlsx"
    return f"稀土冶炼厂石膏{start.month}月{start.day}日-{end.month}月{end.day}日统计.xlsx"


def summarize_roots(
    input_roots: list[Path],
    start: date,
    end: date,
    out_workshop: str,
    in_workshop: str,
    template_path: Path,
    output_path: Path,
    goods_name: str = "石膏",
) -> tuple[int, Path]:
    """按 [start, end] 时间段统计两个车间的车数与总净重,输出到统计模板.

    out_workshop: 填「发出」列(D/E)的车间名
    in_workshop:  填「收到」列(F/G)的车间名
    返回 (有数据的天数, 输出路径).
    """
    rows = _collect(input_roots)
    # {(车间名, 日期): (车数, 总净重)}
    index: dict[tuple[str, date], tuple[int, float]] = {}
    for name, day, count, total_net in rows:
        c, w = index.get((name, day), (0, 0.0))
        index[(name, day)] = (c + count, round(w + total_net, 2))

    # 生成时间段内每一天
    days: list[date] = []
    d = start
    while d <= end:
        days.append(d)
        d += timedelta(days=1)

    used = 0

    def _populate(wb) -> None:
        nonlocal used
        ws = wb.active

        header_row = _find_header_row(ws)
        if header_row is None:
            header_row = _FALLBACK_HEADER_ROW
        data_start = header_row + 1

        total_row = _find_total_row(ws, data_start)
        if total_row is None:
            total_row = ws.max_row + 1
            if total_row > data_start:
                _copy_row_style(ws, total_row - 1, total_row)

        n = len(days)
        available = total_row - data_start
        if n > available:
            ws.insert_rows(total_row, n - available)
            for r in range(total_row, total_row + (n - available)):
                _copy_row_style(ws, data_start, r)
            total_row += n - available
        elif n < available:
            ws.delete_rows(data_start + n, available - n)
            total_row = data_start + n

        # 清空数据区旧值(保留样式)
        for r in range(data_start, total_row):
            for c in range(1, 10):
                ws.cell(row=r, column=c).value = None

        # 逐日写入(H=D+F 合计车数, I=E+G 合计重量)
        used = 0
        for i, day in enumerate(days):
            r = data_start + i
            out_c, out_w = index.get((out_workshop, day), (None, None))
            in_c, in_w = index.get((in_workshop, day), (None, None))
            if out_c or in_c:
                used += 1
            ws.cell(row=r, column=1, value=i + 1)
            ws.cell(row=r, column=2, value=f"{day.year}.{day.month}.{day.day}")
            ws.cell(row=r, column=3, value=safe_cell_value(goods_name))
            if out_c:
                ws.cell(row=r, column=4, value=out_c)
            if out_w is not None:
                ws.cell(row=r, column=5, value=out_w)
            if in_c:
                ws.cell(row=r, column=6, value=in_c)
            if in_w is not None:
                ws.cell(row=r, column=7, value=in_w)
            ws.cell(row=r, column=8, value=f"=D{r}+F{r}")
            ws.cell(row=r, column=9, value=f"=E{r}+G{r}")

        # 合计行
        last = data_start + n - 1
        ws.cell(row=total_row, column=1, value="合计")
        ws.cell(row=total_row, column=2, value=None)
        ws.cell(row=total_row, column=3, value=None)
        ws.cell(row=total_row, column=4, value=f"=SUM(D{data_start}:D{last})")
        ws.cell(row=total_row, column=5, value=f"=SUM(E{data_start}:E{last})")
        ws.cell(row=total_row, column=6, value=f"=SUM(F{data_start}:F{last})")
        ws.cell(row=total_row, column=7, value=f"=SUM(G{data_start}:G{last})")
        ws.cell(row=total_row, column=8, value=f"=D{total_row}+F{total_row}")
        ws.cell(row=total_row, column=9, value=f"=E{total_row}+G{total_row}")

        # 标题:模板里已有日期范围则替换;没有则保持原样(与手算表一致)
        title_cell = ws.cell(row=1, column=1)
        if isinstance(title_cell.value, str) and _TITLE_RANGE_RE.search(title_cell.value):
            rng = f"（{start.strftime('%Y.%m.%d')}至{end.strftime('%Y.%m.%d')}）"
            title_cell.value = safe_cell_value(_TITLE_RANGE_RE.sub(rng, title_cell.value))

    _atomic_copy_and_edit(template_path, output_path, _populate)
    return used, output_path
