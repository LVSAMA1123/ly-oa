"""本地文件与单元格内容安全边界。

Excel 单元格内容来自 OCR 文本/文件名/配置，属于不可信输入：
- 以 = + - @ 开头的字符串会被 Excel/WPS 当作公式执行；
- 超链接与自动打开路径若指向 UNC/外部位置，会触发 NTLM 外联或任意程序启动。
"""
from __future__ import annotations

import re
from datetime import date, datetime, time
from pathlib import Path
from typing import Sequence

MAX_CELL_CHARS = 32767  # Excel 单单元格字符上限
_ILLEGAL_XML_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_FORMULA_STARTERS = ("=", "+", "-", "@", "\t", "\r")


def safe_cell_value(value):
    """把不可信数据转为安全的 Excel 单元格值，数字/日期等原样保留。"""
    if value is None or isinstance(value, (int, float, bool, datetime, date, time)):
        return value
    if not isinstance(value, str):
        return value
    s = _ILLEGAL_XML_CHARS.sub("", value)
    if len(s) > MAX_CELL_CHARS:
        s = s[:MAX_CELL_CHARS]
    if s.lstrip(" \u00a0").startswith(_FORMULA_STARTERS):
        return "'" + s
    return s


def _is_unc(raw: Path) -> bool:
    s = str(raw)
    return s.startswith(("\\\\", "//")) or raw.anchor.startswith("\\\\")


def is_within_roots(path: Path, allowed_roots: Sequence[Path]) -> bool:
    """判断 path（解析符号链接/junction 后）是否位于允许的根目录内。"""
    try:
        p = path.resolve()
        for root in allowed_roots:
            try:
                if p.is_relative_to(root.resolve()):
                    return True
            except OSError:
                continue
    except (OSError, ValueError, RuntimeError):
        return False
    return False


def is_safe_local_file(
    path: str | Path | None,
    allowed_roots: Sequence[Path] | None = None,
    allowed_suffixes: Sequence[str] | None = None,
) -> bool:
    """校验为真实存在的本机普通文件，拒绝 UNC、相对路径、越界路径与错误后缀。"""
    if path is None:
        return False
    try:
        raw = Path(path)
        if _is_unc(raw) or not raw.is_absolute():
            return False
        p = raw.resolve(strict=True)
    except (OSError, ValueError, RuntimeError):
        return False
    if _is_unc(p) or not p.is_file():
        return False
    if allowed_suffixes:
        suffixes = {s.lower() for s in allowed_suffixes}
        if p.suffix.lower() not in suffixes:
            return False
    if allowed_roots is not None and not is_within_roots(p, allowed_roots):
        return False
    return True


def safe_hyperlink_path(
    path: str | Path | None,
    allowed_roots: Sequence[Path] | None = None,
) -> str | None:
    """返回可写入 Excel 超链接的本地绝对路径；不安全时返回 None（不写超链接）。"""
    if not is_safe_local_file(path, allowed_roots=allowed_roots):
        return None
    return str(Path(path).resolve())


def validate_output_path(
    path: str | Path,
    allowed_roots: Sequence[Path],
    allowed_suffixes: Sequence[str] = (".xlsx",),
) -> Path:
    """校验自动打开的输出文件位于允许目录内，否则抛 ValueError。"""
    raw = Path(path)
    if not is_safe_local_file(raw, allowed_roots=allowed_roots,
                              allowed_suffixes=allowed_suffixes):
        raise ValueError(f"输出路径不在允许的目录内或不是有效文件: {path}")
    return raw.resolve()
