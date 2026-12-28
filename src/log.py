"""统一日志:单文件文本日志,包含每次运行汇总与每张图片明细."""
from __future__ import annotations

import logging
import re
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

MAX_LOG_BYTES = 5 * 1024 * 1024   # 单个运行日志上限 5MB
LOG_BACKUPS = 3                   # 保留 3 份轮转备份
MAX_CRASH_LINES = 12              # errors.log 最多记录 12 行栈信息


def _ensure_logger(path: Path) -> logging.Logger:
    """为指定日志文件创建轮转 logger(不带默认 handler,避免重复输出到控制台)."""
    # 用日志文件路径做 logger 名,保证同一文件复用同一 logger
    name = f"lyoa_{path.resolve()}"
    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)

    # 已添加过 handler 直接复用
    if logger.handlers:
        return logger

    logger.propagate = False
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        path, maxBytes=MAX_LOG_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8")
    handler.setLevel(logging.INFO)
    handler.setFormatter(logging.Formatter("[%(asctime)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    logger.addHandler(handler)
    return logger


def short_traceback(exc_text: str, max_lines: int = MAX_CRASH_LINES,
                    base: Path | None = None) -> str:
    """精简异常堆栈:限制行数并对本地绝对路径脱敏。"""
    lines = exc_text.strip().splitlines()
    if len(lines) > max_lines:
        lines = lines[-max_lines:]
    text = "\n".join(lines)
    if base is not None:
        text = text.replace(str(base), "<APP>")
        text = text.replace(str(base.resolve()), "<APP>")
    # 其它盘符绝对路径只保留文件名,减少用户目录等路径信息泄漏
    text = re.sub(r"[A-Za-z]:\\[^\s\"',)]+", lambda m: Path(m.group(0)).name, text)
    return text


def append_crash_log(path: Path, text: str,
                     max_bytes: int = MAX_LOG_BYTES,
                     backup_count: int = LOG_BACKUPS) -> None:
    """追加崩溃摘要,超过阈值时轮转,避免 errors.log 无限膨胀。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.stat().st_size > max_bytes:
        for i in range(backup_count - 1, 0, -1):
            src = path.with_name(f"{path.name}.{i}")
            dst = path.with_name(f"{path.name}.{i + 1}")
            if src.exists():
                src.replace(dst)
        path.replace(path.with_name(f"{path.name}.1"))
    with path.open("a", encoding="utf-8") as f:
        f.write(text)


def log_run(
    log_file: Path,
    mode: str,
    target: str,
    src_dirs: list[Path] | str,
    n_img: int | str = "",
    ok: int | str = "",
    fail: int | str = "",
    n_yellow: int | str = "",
    out: str = "",
    status: str = "OK",
) -> None:
    """记录一次运行的汇总信息."""
    src = ";".join(str(d) for d in src_dirs) if isinstance(src_dirs, list) else src_dirs
    msg = (
        f"[RUN] mode={mode} date={target} src=\"{src}\" "
        f"images={n_img} ok={ok} fail={fail} yellow={n_yellow} "
        f"out=\"{out}\" status={status}"
    )
    _ensure_logger(log_file).info(msg)


def log_image(
    log_file: Path,
    image: str,
    status: str,
    message: str = "",
    manual_path: str = "",
) -> None:
    """记录单张图片的处理结果."""
    parts = [f"[IMG] {image} {status}"]
    if message:
        parts.append(message)
    if manual_path:
        parts.append(f"-> \"{manual_path}\"")
    _ensure_logger(log_file).info(" ".join(parts))


def log_error(log_file: Path, message: str) -> None:
    """记录异常或错误信息."""
    _ensure_logger(log_file).error(f"[ERR] {message}")


def log_output(log_file: Path, path: str) -> None:
    """记录一次生成的输出文件路径(供 GUI 在运行结束后自动打开)."""
    _ensure_logger(log_file).info(f"[OUTPUT] {path}")
