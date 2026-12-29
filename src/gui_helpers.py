"""GUI 复用的纯辅助逻辑（不依赖 tkinter，便于单元测试与后台线程调用）。"""
from __future__ import annotations

import hashlib
import re
import threading
from collections import OrderedDict
from pathlib import Path


class _BoundedCache(OrderedDict):
    """线程安全的有界 LRU 缓存，避免缩略图/日期识别结果无限累积。"""
    def __init__(self, maxsize: int = 256) -> None:
        super().__init__()
        self.maxsize = max(1, int(maxsize))
        self._lock = threading.Lock()

    def lookup(self, key):
        with self._lock:
            if key not in self:
                return None, False
            self.move_to_end(key)
            return self[key], True

    def store(self, key, value) -> None:
        with self._lock:
            self[key] = value
            self.move_to_end(key)
            while len(self) > self.maxsize:
                self.popitem(last=False)


def log_files_signature(log_files) -> tuple:
    """日志文件的 (路径, mtime_ns, size) 签名，用于缓存失效判定。"""
    sig = []
    for f in log_files:
        try:
            st = f.stat()
            sig.append((str(f), st.st_mtime_ns, st.st_size))
        except OSError:
            sig.append((str(f), -1, -1))
    return tuple(sig)


def parse_all_runs(log_files) -> list[dict]:
    """从所有日志解析 [RUN] 行 → 运行记录列表(新到旧,同日同模式取最新一次)."""
    latest: dict[tuple[str, str], dict] = {}
    for f in log_files:
        try:
            lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            if "[RUN]" not in line:
                continue
            rec = {"_file": f.name}
            for key in ("mode", "date", "images", "ok", "fail", "yellow", "status"):
                m = re.search(rf"\b{key}=(\S+)", line)
                rec[key] = m.group(1) if m else ""
            ts = re.search(r"\[([\d\- :]+)\]", line)
            rec["time"] = ts.group(1) if ts else ""
            latest.setdefault((rec["date"], rec["mode"]), rec)
    return sorted(latest.values(),
                  key=lambda r: (r.get("date", ""), r.get("time", "")),
                  reverse=True)


def file_sha256(path: Path, chunk_size: int = 1 << 20) -> str | None:
    """流式计算文件内容 SHA-256（hex）；文件不可读时返回 None。"""
    try:
        h = hashlib.sha256()
        with path.open("rb") as f:
            while True:
                chunk = f.read(chunk_size)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def same_photo_content(a: Path, b: Path, chunk_size: int = 1 << 20) -> bool:
    """逐块 SHA-256 比对两张照片内容是否一致（先比大小快速排除）。

    仅按文件大小判断会把不同照片误判为同一张，导致归位时漏移/误跳过。
    任一文件不可读时返回 False，交由调用方使用 _free_name 避免覆盖。
    """
    try:
        if a.resolve() == b.resolve():
            return True
        sa, sb = a.stat(), b.stat()
        if sa.st_size != sb.st_size:
            return False
        ha, hb = hashlib.sha256(), hashlib.sha256()
        with a.open("rb") as fa, b.open("rb") as fb:
            while True:
                ca, cb = fa.read(chunk_size), fb.read(chunk_size)
                if not ca and not cb:
                    break
                ha.update(ca)
                hb.update(cb)
        return ha.digest() == hb.digest()
    except OSError:
        return False
