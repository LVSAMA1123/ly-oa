"""每天新建一个 xlsx:基于参考模板复制样式,写入当日所有记录."""
from __future__ import annotations

import os
import shutil
import tempfile
from copy import copy
from datetime import datetime
from pathlib import Path
from itertools import combinations
from typing import Sequence

from openpyxl import load_workbook
from openpyxl.cell.cell import MergedCell
from openpyxl.styles import PatternFill

from .safe_io import safe_cell_value, safe_hyperlink_path
from .validate import (
    COL_序号, COL_装车日期, COL_装车时间, COL_货品, COL_车牌, COL_司机,
    COL_皮重, COL_毛重, COL_净重, COL_备注, Record,
)

_RED_FILL = PatternFill("solid", fgColor="FF0000")
_YELLOW_FILL = PatternFill("solid", fgColor="FFFF00")


_MISSING = object()


def find_duplicate_rows(fields_all: Sequence[Sequence]) -> set[int]:
    """找出「任意 3 个(含)以上字段同时非空且相等」的行下标。

    5 个字段里 ≥3 个相同,必然命中 C(5,3)=10 种三字段组合之一。
    对每种组合按三元组哈希分桶,同桶内即互为重复:
    复杂度从两两比较的 O(n²) 降为 O(10·n),与暴力比较严格等价。
    空值用哨兵占位而非剔除,保证字段位置不偏移。
    """
    normalized = [
        tuple(_MISSING if v is None or str(v) == "" else v for v in row)
        for row in fields_all
    ]
    dup_rows: set[int] = set()
    n_fields = max((len(row) for row in normalized), default=0)
    for combo in combinations(range(n_fields), 3):
        buckets: dict[tuple, list[int]] = {}
        for i, row in enumerate(normalized):
            if len(row) <= max(combo):
                continue
            key = tuple(row[c] for c in combo)
            if _MISSING in key:
                continue
            buckets.setdefault(key, []).append(i)
        for idxs in buckets.values():
            if len(idxs) > 1:
                dup_rows.update(idxs)
    return dup_rows


def _dt_to_excel_time(dt: datetime) -> float:
    """datetime → Excel 时间小数."""
    t = dt.time()
    return (t.hour * 3600 + t.minute * 60 + t.second) / 86400.0


_FILENAME_PREFIX = {
    "环保车间": "华美石膏废料日统计表",
    "六车间": "六车间石膏废料日统计表",
}


def date_to_filename(date: datetime, workshop: str | None = None) -> str:
    """按车间生成日报文件名:环保车间→华美石膏废料日统计表MMDD,
    六车间→六车间石膏废料日统计表MMDD,其他车间用默认前缀."""
    prefix = _FILENAME_PREFIX.get(workshop or "", "固废填埋日统计表")
    return f"{prefix}{date.month:02d}{date.day:02d}.xlsx"


def _atomic_copy_and_edit(
    source: Path,
    output_path: Path,
    populate,
) -> None:
    """从模板复制到临时文件、填充工作簿、关闭句柄后原子替换目标。

    替换前备份已有目标为 `<文件名>.bak.xlsx`（可被 Excel 直接打开，扫描侧会跳过 .bak.）。
    任何失败都会清理临时文件并保留原目标。
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{output_path.stem}_", suffix=".xlsx", dir=str(output_path.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    replaced = False
    try:
        shutil.copy(source, tmp_path)
        wb = load_workbook(tmp_path)
        try:
            populate(wb)
            wb.save(tmp_path)
        finally:
            wb.close()
        if output_path.exists():
            backup = output_path.with_name(f"{output_path.stem}.bak.xlsx")
            shutil.copy2(output_path, backup)
        os.replace(tmp_path, output_path)
        replaced = True
    finally:
        if not replaced:
            tmp_path.unlink(missing_ok=True)


def create_daily_xlsx(
    records: list[Record],
    yellow_marks_per_row: list[dict[str, str]],
    output_path: Path,
    reference_path: Path,
    image_paths: list[Path] | None = None,
    workshop_name: str = "",
    allowed_roots: Sequence[Path] | None = None,
) -> None:
    """每天新建一个 xlsx.

    1. 从参考模板原子生成目标文件(包含样式 + 表头 + 总行结构)
    2. 裁剪模板多放的空白数据行,使合计行紧跟最后一条记录(不足时扩容并补样式)
    3. 清掉参考里 row 3+ 的数据(但保留 row 1/2 表头和最后总行)
    4. 写入 records 到 row 3 开始
    5. 备注列写入安全的编号文本 + 本地照片超链接
    6. 更新总行的 COUNTA/SUM 公式并按车间名更新标题(A1)
    """
    def _populate(wb) -> None:
        ws = wb.active  # 第一个 sheet,通常是 Sheet1

        # 按数据源目录名(车间名)更新标题
        if workshop_name:
            title_cell = ws.cell(row=1, column=1)
            if title_cell.value and isinstance(title_cell.value, str):
                title_cell.value = safe_cell_value(
                    title_cell.value.replace("示例车间A", workshop_name))

        # 找最后一行(参考里的总行"合计"在 row 34 左右)
        total_row = None
        for r in range(3, ws.max_row + 1):
            cv = ws.cell(row=r, column=1).value
            if isinstance(cv, str) and "合计" in cv:
                total_row = r
                break
        if total_row is None:
            total_row = ws.max_row

        # openpyxl 的 insert_rows/delete_rows 不会自动移动合并单元格,
        # 先取消所有合并区域,调整行数后再按需重新合并
        merged_ranges = list(ws.merged_cells.ranges)
        for mr in merged_ranges:
            ws.unmerge_cells(str(mr))

        # 记下模板数据行样式(行高 + 单元格样式),扩容时套用,保持边框一致
        data_row_style = [copy(ws.cell(row=3, column=c)._style) for c in range(1, 11)]
        data_row_height = ws.row_dimensions[3].height

        # 合计行紧跟最后一条数据:删掉模板为防溢出多放的空白行,
        # 若记录数超过模板预留行数则插入并补齐样式
        target_total = 3 + len(records)
        if total_row < target_total:
            rows_to_insert = target_total - total_row
            ws.insert_rows(total_row, rows_to_insert)
            for r in range(total_row, target_total):
                for c in range(1, 11):
                    ws.cell(row=r, column=c)._style = copy(data_row_style[c - 1])
                if data_row_height:
                    ws.row_dimensions[r].height = data_row_height
        elif total_row > target_total:
            ws.delete_rows(target_total, total_row - target_total)
        total_row = target_total

        # 清理模板遗留的超出总行的行尺寸(如预设 100 行行高)
        for r in list(ws.row_dimensions):
            if r > total_row:
                del ws.row_dimensions[r]

        # 清掉 row 3 ~ total_row-1 的数据(保留样式);跳过合并单元格
        for r in range(3, total_row):
            for c in range(1, 11):
                cell = ws.cell(row=r, column=c)
                if not isinstance(cell, MergedCell):
                    cell.value = None

        # 重复检测:车牌/装车时间/皮重/毛重/净重 5 个字段中,任意 3 个(含)以上相同即视为重复,整行标红
        fields_all = [(
            rec.车牌号,
            rec.装车日期.time() if rec.装车日期 else None,
            rec.皮重_吨, rec.毛重_吨, rec.净重_吨,
        ) for rec in records]
        dup_rows = find_duplicate_rows(fields_all)

        # 写入新数据
        for i, (rec, yellows) in enumerate(zip(records, yellow_marks_per_row)):
            r = 3 + i
            if i in dup_rows:
                for c in range(1, 11):
                    cell = ws.cell(row=r, column=c)
                    if not isinstance(cell, MergedCell):
                        cell.fill = _RED_FILL
            cell = ws.cell(row=r, column=1)
            if not isinstance(cell, MergedCell):
                cell.value = i + 1  # 序号
            if rec.装车日期:
                cell = ws.cell(row=r, column=2)
                if not isinstance(cell, MergedCell):
                    cell.value = rec.装车日期.date()
                cell = ws.cell(row=r, column=3)
                if not isinstance(cell, MergedCell):
                    cell.value = _dt_to_excel_time(rec.装车日期)
                    # 固定为时间显示格式,避免示例模板(General)把时间显示成 0.411678 小数
                    cell.number_format = "h:mm:ss;@"
            cell = ws.cell(row=r, column=4)
            if not isinstance(cell, MergedCell):
                cell.value = safe_cell_value(rec.货品名称)
            cell = ws.cell(row=r, column=5)
            if not isinstance(cell, MergedCell):
                cell.value = safe_cell_value(rec.车牌号)
            cell = ws.cell(row=r, column=6)
            if not isinstance(cell, MergedCell):
                cell.value = safe_cell_value(rec.司机姓名)
            if rec.皮重_吨 is not None:
                cell = ws.cell(row=r, column=7)
                if not isinstance(cell, MergedCell):
                    cell.value = round(rec.皮重_吨, 2)
            if rec.毛重_吨 is not None:
                cell = ws.cell(row=r, column=8)
                if not isinstance(cell, MergedCell):
                    cell.value = round(rec.毛重_吨, 2)
            if rec.净重_吨 is not None:
                cell = ws.cell(row=r, column=9)
                if not isinstance(cell, MergedCell):
                    cell.value = round(rec.净重_吨, 2)

            # 备注列(J)写入编号/失败提示 + 安全的本地照片超链接
            if image_paths and i < len(image_paths):
                cell = ws.cell(row=r, column=10)
                if not isinstance(cell, MergedCell):
                    if COL_备注 in yellows:
                        base_text = "识别失败，查看照片"
                    elif rec.备注:
                        base_text = f"{rec.备注} | 查看照片"
                    else:
                        base_text = "查看照片"
                    cell.value = safe_cell_value(base_text)
                    cell.hyperlink = safe_hyperlink_path(image_paths[i], allowed_roots)

            # 标黄(重复行已整行标红,红优先,不再覆盖)
            if i not in dup_rows:
                for col_letter in yellows:
                    cell = ws[f"{col_letter}{r}"]
                    if not isinstance(cell, MergedCell):
                        cell.fill = _YELLOW_FILL

        # 更新总行(用新数据范围)
        last_data_row = total_row - 1
        if last_data_row >= 3:
            cell = ws.cell(row=total_row, column=2)
            if not isinstance(cell, MergedCell):
                cell.value = f'=COUNTA(A3:A{last_data_row})&"条记录"'
            cell = ws.cell(row=total_row, column=7)
            if not isinstance(cell, MergedCell):
                cell.value = f"=SUM(G3:G{last_data_row})"
            cell = ws.cell(row=total_row, column=8)
            if not isinstance(cell, MergedCell):
                cell.value = f"=SUM(H3:H{last_data_row})"
            cell = ws.cell(row=total_row, column=9)
            if not isinstance(cell, MergedCell):
                cell.value = f"=SUM(I3:I{last_data_row})"
        else:
            for c in (2, 7, 8, 9):
                cell = ws.cell(row=total_row, column=c)
                if not isinstance(cell, MergedCell):
                    cell.value = None

        # 重新合并标题行和合计行
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=10)
        if total_row > 3:
            ws.merge_cells(start_row=total_row, start_column=2, end_row=total_row, end_column=6)

    _atomic_copy_and_edit(reference_path, output_path, _populate)


def append_to_default_sheet(
    xlsx_path: Path, pr, day_label: str | None = None
) -> tuple[int, str]:
    """保留原行为(调试用):往现有 xlsx 的 Sheet1 追加一行."""
    wb = load_workbook(xlsx_path)
    try:
        ws = wb["Sheet1"] if "Sheet1" in wb.sheetnames else wb[wb.sheetnames[0]]
        end_row = 3
        while ws.cell(row=end_row, column=1).value is not None:
            end_row += 1
        new_row = end_row
        rec = pr.record
        last_serial = ws.cell(row=end_row - 1, column=1).value if end_row > 3 else 0
        ws.cell(row=new_row, column=1, value=(last_serial or 0) + 1)
        if rec.装车日期:
            ws.cell(row=new_row, column=2, value=rec.装车日期.date())
            ws.cell(row=new_row, column=3, value=_dt_to_excel_time(rec.装车日期))
        ws.cell(row=new_row, column=4, value=safe_cell_value(rec.货品名称))
        ws.cell(row=new_row, column=5, value=safe_cell_value(rec.车牌号))
        ws.cell(row=new_row, column=6, value=safe_cell_value(rec.司机姓名))
        if rec.皮重_吨 is not None:
            ws.cell(row=new_row, column=7, value=round(rec.皮重_吨, 2))
        if rec.毛重_吨 is not None:
            ws.cell(row=new_row, column=8, value=round(rec.毛重_吨, 2))
        if rec.净重_吨 is not None:
            ws.cell(row=new_row, column=9, value=round(rec.净重_吨, 2))
        for col_letter in pr.yellow_marks:
            ws[f"{col_letter}{new_row}"].fill = _YELLOW_FILL
        total_row = None
        for row in ws.iter_rows():
            for cell in row:
                if isinstance(cell.value, str) and cell.value.strip() == "合计":
                    total_row = cell.row
                    break
            if total_row:
                break
        if total_row:
            ws.cell(row=total_row, column=9, value=f"=SUM(I3:I{new_row})")
        wb.save(xlsx_path)
        return new_row, "Sheet1"
    finally:
        wb.close()
