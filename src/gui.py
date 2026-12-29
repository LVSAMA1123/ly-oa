"""ly-OA 收料单日报工具 · 仪表盘风格 GUI.

设计语言:左侧导航 + 顶栏 + 内容区,浅紫灰工作区 / 白色卡片 / 谷歌蓝主色.
四个页面:仪表盘 / 照片整理 / 运行日志 / 配置.
业务逻辑(跑昨天/指定日期/汇总/定时任务/通知)与原版本保持一致.
"""
from __future__ import annotations

import configparser
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
from datetime import date, datetime, timedelta
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from .config import Config, base_dir, validate_ocr_params
from .gui_helpers import (
    _BoundedCache, file_sha256, log_files_signature, parse_all_runs,
    same_photo_content,
)
from .notify import notify
from .safe_io import (
    atomic_write_text, config_text, schtasks_tr,
    validate_output_path, validate_task_exe,
)

try:
    from PIL import Image, ImageTk
    _HAS_PIL = True
except ImportError:
    _HAS_PIL = False

DEFAULT_TASK_NAME = "收料单日报"
DEFAULT_TASK_TIME = "08:30"

IMG_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tif", ".tiff"}

# 目录名日期解析:与 src/main.py 的 _find_date_dirs 保持一致(轻量副本,避免 GUI 导入 OCR 重依赖)
_DATE_DIR_PATTERNS = [
    re.compile(r"^(\d{4})年0?(\d{1,2})月0?(\d{1,2})日$"),
    re.compile(r"^(\d{4})[-./](\d{1,2})[-./](\d{1,2})$"),
    re.compile(r"^(\d{4})(\d{2})(\d{2})$"),
]


def _parse_dir_date(name: str) -> date | None:
    """从目录名解析日期,支持 2026年8月12日 / 2026-08-12 / 2026.08.12 / 20260812."""
    for pat in _DATE_DIR_PATTERNS:
        m = pat.match(name)
        if m:
            try:
                return date(int(m[1]), int(m[2]), int(m[3]))
            except ValueError:
                continue
    return None


# ------------------------------------------------------------------
# 主题 Token(与设计稿一致)
# ------------------------------------------------------------------
class T:
    BG = "#F7F8FC"            # 内容区底色
    SIDEBAR = "#EEF1F8"       # 侧边栏
    CARD = "#FFFFFF"          # 卡片
    PRIMARY = "#1A73E8"       # 主色
    PRIMARY_LT = "#E8F0FE"    # 主色浅底
    SUCCESS = "#34A853"
    SUCCESS_LT = "#E6F4EA"
    WARN = "#FBBC04"
    WARN_LT = "#FEF7E0"
    DANGER = "#EA4335"
    DANGER_LT = "#FCE8E6"
    TEXT = "#202124"
    TEXT2 = "#5F6368"
    MUTED = "#9AA0A6"
    BORDER = "#E8EAED"
    DIVIDER = "#DDE2EC"
    HOVER = "#F1F3F4"
    CHIP = "#F8F9FA"

    FONT = "Microsoft YaHei"
    F_TITLE = (FONT, 16, "bold")
    F_PAGE = (FONT, 15, "bold")
    F_SUB = (FONT, 9)
    F_TINY = (FONT, 8)
    F_BODY = (FONT, 10)
    F_LABEL = (FONT, 9)
    F_KPI = (FONT, 22, "bold")
    F_NAV = (FONT, 10)


STATUS_COLORS = {
    "idle": ("#E8F0FE", "#1A73E8"),
    "running": ("#FEF7E0", "#8A6D00"),
    "ok": ("#E6F4EA", "#1E7E34"),
    "warn": ("#FEF7E0", "#8A6D00"),
    "error": ("#FCE8E6", "#B3261E"),
}

# 运行记录结果徽章配色
OUTCOME_COLORS = {
    "ok":    (T.SUCCESS_LT, T.SUCCESS),
    "warn":  (T.WARN_LT, "#8A6D00"),
    "idle":  ("#EEF2F7", T.TEXT2),
    "error": (T.DANGER_LT, T.DANGER),
}


def run_outcome(rec: dict, exit_code=None) -> tuple[str, str]:
    """判定一次运行的真实结果,返回 (徽章文字, 颜色类型).

    依据 main.py 的写入约定:
      - [RUN] status="完成" 且 fail=0 且 yellow=0  → 成功完成(绿)
      - [RUN] status="完成" 但 fail>0 或 yellow>0  → 部分异常(橙)
      - [RUN] status="无输入"                       → 无输入(灰)
      - 子进程退出码非 0/2 或 status 含失败/错误    → 执行失败(红)
      - 退出码 2(有失败或标黄)                      → 部分异常(橙)
    """
    def _num(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return 0

    fail, yellow = _num(rec.get("fail")), _num(rec.get("yellow"))
    status = (rec.get("status") or "").strip()
    sl = status.lower()

    if exit_code is not None and exit_code not in (0, 2):
        return "执行失败", "error"
    if "无输入" in status or sl in ("no_input", "noinput", "empty"):
        return "无输入", "idle"
    if any(k in status for k in ("失败", "异常", "错误", "中断")) or sl in ("failed", "error", "exception"):
        return "执行失败", "error"
    if exit_code == 2:
        return "部分异常", "warn"
    if "成功" in status or "完成" in status or sl in ("ok", "success", "done"):
        if fail > 0 or yellow > 0:
            return "部分异常", "warn"
        return "成功完成", "ok"
    if fail > 0 or yellow > 0:
        return "部分异常", "warn"
    return "状态未知", "warn"


def read_run_log_lines(log_path: Path, offset: int | None = None) -> list[str]:
    """读取日志行;给定 offset 时只读该字节偏移之后新增的部分(即本次运行).

    offset 取自子进程启动前的日志文件大小,因此同一天重复运行或只跑单个目录时,
    不会把历史运行生成的 [OUTPUT] / 总计 串进来。
    """
    try:
        if offset is None:
            return log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        with log_path.open("rb") as f:
            f.seek(min(offset, log_path.stat().st_size))
            tail = f.read().decode("utf-8", errors="replace")
        if offset > 0:
            tail = tail.lstrip("\r\n")
            first, sep, rest = tail.partition("\n")
            # 偏移恰好落在某行中间时,丢弃首段残行
            if sep and not first.startswith("["):
                tail = rest
        return tail.splitlines()
    except OSError:
        return []


# ------------------------------------------------------------------
# 图标:从设计稿 SVG 渲染的白色透明 PNG,运行时按主题色染色后显示.
# ------------------------------------------------------------------
_ICON_CACHE: dict[tuple[str, str, int], object] = {}


def _icon_file(name: str) -> Path | None:
    """定位图标 PNG;打包模式从 _MEIPASS/assets/icons,源码模式从 src/assets/icons."""
    if getattr(sys, "frozen", False):
        root = Path(getattr(sys, "_MEIPASS", "."))
    else:
        root = Path(__file__).resolve().parent
    p = root / "assets" / "icons" / f"{name}.png"
    return p if p.exists() else None


def draw_icon(c: tk.Canvas, name: str, color: str, cx: float, cy: float, size: int = 20):
    """在 Canvas 坐标 (cx,cy) 绘制图标(按 color 染色),无 PNG 时回退为空心圆."""
    if not _HAS_PIL:
        return
    key = (name, color, size)
    photo = _ICON_CACHE.get(key)
    if photo is None:
        p = _icon_file(name)
        if p is None:
            return
        try:
            src = Image.open(p).convert("RGBA")
            # 白色 PNG 只取 alpha 作为形状蒙版, RGB 换成目标色
            rgb = tuple(int(color.lstrip("#")[i:i + 2], 16)
                        for i in (0, 2, 4))
            solid = Image.new("RGBA", src.size, rgb + (255,))
            solid.putalpha(src.getchannel("A"))
            solid = solid.resize((size, size), Image.LANCZOS)
            photo = ImageTk.PhotoImage(solid)
            _ICON_CACHE[key] = photo
        except Exception:
            return
    if photo is not None:
        c.create_image(cx, cy, image=photo, anchor="center")


# ------------------------------------------------------------------
# 可复用组件
# ------------------------------------------------------------------
class RoundedButton(tk.Canvas):
    """自绘圆角按钮:command / state / hover 高亮."""

    def __init__(self, parent, text="", command=None, *, bg=T.PRIMARY, fg="#FFFFFF",
                 hover_bg=None, outline=None, width=110, height=34, radius=16,
                 font=None, icon=None):
        parent_bg = parent.cget("bg") or T.BG
        super().__init__(parent, width=width, height=height, bg=parent_bg,
                         highlightthickness=0, bd=0, cursor="hand2")
        self._text = text
        self._command = command
        self._bg = bg
        self._fg = fg
        self._hover_bg = hover_bg or self._darken(bg)
        self._outline = outline
        self._bw, self._bh, self._radius = width, height, radius
        self._font = font or T.F_LABEL
        self._disabled = False
        self._icon = icon
        self._draw()
        self.bind("<Button-1>", self._on_click)
        self.bind("<Enter>", lambda e: self._draw(self._hover_bg) if not self._disabled else None)
        self.bind("<Leave>", lambda e: self._draw(self._bg) if not self._disabled else None)

    @staticmethod
    def _darken(hex_color, factor=0.85):
        c = hex_color.lstrip("#")
        try:
            r, g, b = (int(int(c[i:i + 2], 16) * factor) for i in (0, 2, 4))
        except (ValueError, IndexError):
            return hex_color
        return f"#{r:02x}{g:02x}{b:02x}"

    def _round(self, x1, y1, x2, y2, r, **kw):
        pts = (x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
               x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
               x1, y2, x1, y2 - r, x1, y1 + r, x1, y1)
        return self.create_polygon(pts, smooth=True, **kw)

    def _draw(self, fill=None):
        self.delete("all")
        if self._disabled:
            fill, fg = "#DFE4EA", "#A0A0A0"
        else:
            fill, fg = fill or self._bg, self._fg
        r = min(self._radius, (self._bh - 2) // 2)
        self._round(1, 1, self._bw - 1, self._bh - 1, r,
                    fill=fill, outline=self._outline or fill)
        tx = (self._bw) // 2
        if self._icon:
            draw_icon(self, self._icon, fg, 18, self._bh // 2, 16)
            tx = (self._bw + 22) // 2
        self.create_text(tx, self._bh // 2, text=self._text, font=self._font, fill=fg)

    def _on_click(self, e):
        if not self._disabled and self._command:
            self._command()

    def set_text(self, text):
        self._text = text
        self._draw()

    def set_style(self, bg=None, fg=None, hover_bg=None, outline=None):
        """动态切换按钮配色(用于选中/未选中态)."""
        if bg is not None:
            self._bg = bg
        if fg is not None:
            self._fg = fg
        if hover_bg is not None:
            self._hover_bg = hover_bg
        if outline is not None:
            self._outline = outline
        self._draw()

    def config(self, **kw):
        if "state" in kw:
            self._disabled = (kw.pop("state") == "disabled")
            self._draw()
        if kw:
            tk.Canvas.config(self, **kw)


class NavItem(tk.Canvas):
    """侧边栏导航项:选中态浅蓝胶囊 + 蓝色图标文字."""

    def __init__(self, parent, key, icon, label, command, width=208, height=44):
        super().__init__(parent, width=width, height=height, bg=T.SIDEBAR,
                         highlightthickness=0, bd=0, cursor="hand2")
        self.key = key
        self._icon = icon
        self._label = label
        self._command = command
        self._width, self._height = width, height
        self._active = False
        self.bind("<Button-1>", lambda e: self._command())
        self.bind("<Enter>", lambda e: self._draw(hover=True))
        self.bind("<Leave>", lambda e: self._draw())
        self._draw()

    def set_active(self, active: bool):
        self._active = active
        self._draw()

    def _draw(self, hover=False):
        self.delete("all")
        fill = T.PRIMARY_LT if self._active else (T.HOVER if hover else T.SIDEBAR)
        color = T.PRIMARY if self._active else T.TEXT2
        draw_icon(self, self._icon, color, 26, self._height // 2, 20)
        self.create_text(52, self._height // 2, text=self._label,
                         font=(T.FONT, 11, "bold" if self._active else "normal"),
                         fill=color, anchor="w")
        if self._active:
            self.create_rectangle(0, 8, 4, self._height - 8, fill=T.PRIMARY, outline="")


def _round_rect_pts(x1, y1, x2, y2, r):
    """圆角矩形的平滑多边形顶点(沿用按钮的圆角画法)."""
    r = max(0, min(r, (x2 - x1) // 2, (y2 - y1) // 2))
    return (x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
            x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
            x1, y2, x1, y2 - r, x1, y1 + r, x1, y1)


def round_rect(cv: tk.Canvas, x1, y1, x2, y2, r, fill, outline=None, width=1, tag=None):
    """在 Canvas 上画圆角矩形."""
    kw = dict(fill=fill)
    if outline:
        kw.update(outline=outline, width=width)
    if tag:
        kw["tags"] = tag
    return cv.create_polygon(_round_rect_pts(x1, y1, x2, y2, r), smooth=True, **kw)


def round_panel(parent, fill, outline=None, radius=18) -> tk.Frame:
    """圆角矩形容器:外层 Frame 内垫一层 Canvas 画圆角底,子控件照常 pack."""
    parent_bg = parent.cget("bg") or T.BG
    f = tk.Frame(parent, bg=fill, bd=0, highlightthickness=0)
    cv = tk.Canvas(f, bg=parent_bg, highlightthickness=0, bd=0)
    cv.place(x=0, y=0, relwidth=1, relheight=1)

    def _paint(e=None):
        w, h = cv.winfo_width(), cv.winfo_height()
        if w < 4 or h < 4:
            return
        cv.delete("panelbg")
        round_rect(cv, 0, 0, w - 1, h - 1, radius, fill, outline,
                   1 if outline else 0, "panelbg")

    cv.bind("<Configure>", _paint)
    f._round_cv = cv  # 保持引用
    return f


class RoundScrollbar(tk.Canvas):
    """圆角胶囊滚动条:轨道圆角浅灰 + 圆角滑块,兼容 yview / yscrollcommand."""

    def __init__(self, parent, command=None, width=12):
        parent_bg = parent.cget("bg") or T.CARD
        super().__init__(parent, width=width, height=10, bg=parent_bg,
                         highlightthickness=0, bd=0, cursor="hand2")
        self._command = command
        self._first, self._last = 0.0, 1.0
        self._hover = False
        self._dragging = False
        self._start_y = 0
        self._start_moveto = 0.0
        self.bind("<Configure>", lambda e: self._draw())
        self.bind("<Enter>", lambda e: self._set_hover(True))
        self.bind("<Leave>", lambda e: self._set_hover(False))
        self.bind("<Button-1>", self._on_press)
        self.bind("<B1-Motion>", self._on_drag)
        self.bind("<ButtonRelease-1>", lambda e: setattr(self, "_dragging", False))

    def set(self, first, last):
        self._first, self._last = float(first), float(last)
        self._draw()

    def _set_hover(self, on: bool) -> None:
        self._hover = on
        self._draw()

    def _geom(self):
        w, h = self.winfo_width(), self.winfo_height()
        if w < 6 or h < 12:
            return None
        x1, x2 = 2, w - 2
        span = max(1e-6, self._last - self._first)
        denom = max(1e-6, 1.0 - span)
        if span >= 0.9999:
            return (x1, x2, 2, h - 2, None, denom)
        th = max(28, int((h - 4) * span))
        top = 2 + int((h - 4 - th) * (self._first / denom))
        return (x1, x2, 2, h - 2, (top, top + th), denom)

    def _draw(self):
        self.delete("all")
        g = self._geom()
        if not g:
            return
        x1, x2, y1, y2, thumb, _ = g
        r = min(5, (x2 - x1) // 2)
        round_rect(self, x1, y1, x2, y2, r, "#EDF0F6", None)
        if thumb:
            color = "#9FB5D6" if (self._hover or self._dragging) else "#C5D0E0"
            round_rect(self, x1, thumb[0], x2, thumb[1], r, color, None)

    def _on_press(self, e):
        g = self._geom()
        if not g or g[4] is None:
            return
        top, bottom = g[4]
        span = self._last - self._first
        denom = max(1e-6, 1.0 - span)
        self._start_y = e.y
        self._start_moveto = self._first / denom
        self._dragging = True
        if not (top <= e.y <= bottom):
            page = min(0.25, max(span * 0.8, 0.02))
            self._start_moveto = max(0.0, min(1.0,
                self._start_moveto + (-page if e.y < top else page)))
            if self._command:
                self._command("moveto", self._start_moveto)
        self._draw()

    def _on_drag(self, e):
        if not self._dragging:
            return
        h = max(1, self.winfo_height() - 4)
        val = max(0.0, min(1.0, self._start_moveto + (e.y - self._start_y) / h))
        if self._command:
            self._command("moveto", val)


class RoundListbox(tk.Frame):
    """圆角列表:圆角行卡片 + 文件夹图标 + 选中蓝条 + 圆角滚动条.
    兼容 Listbox 的 insert/delete/get/curselection/size 接口.
    """

    def __init__(self, parent, height=8):
        super().__init__(parent, bg=T.CARD, bd=0, highlightthickness=0)
        self._items: list[str] = []
        self._sel: tuple[int, ...] = ()
        self._row_h, self._gap, self._pad = 34, 4, 8
        self._height = height
        body = tk.Frame(self, bg=T.CARD)
        body.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(body, bg="#F8F9FA", highlightthickness=0, bd=0,
                                height=height * (self._row_h + self._gap) + 16)
        self.canvas.pack(side="left", fill="both", expand=True)
        self._sb = RoundScrollbar(body, command=self.canvas.yview)
        self._sb.pack(side="right", fill="y", padx=(4, 0))
        self.canvas.config(yscrollcommand=self._sb.set)
        self.canvas.bind("<Configure>", lambda e: self._draw())
        self.canvas.bind("<Button-1>", self._on_click)
        self.canvas.bind("<MouseWheel>", self._on_wheel)

    def _draw(self):
        c = self.canvas
        c.delete("all")
        w = c.winfo_width()
        if w < 40:
            return
        pad = self._pad
        for i, item in enumerate(self._items):
            y1 = 8 + i * (self._row_h + self._gap)
            y2 = y1 + self._row_h
            sel = i in self._sel
            round_rect(c, pad, y1, w - pad, y2, 10,
                       T.PRIMARY_LT if sel else T.CARD,
                       T.PRIMARY if sel else T.BORDER, 1)
            if sel:
                c.create_rectangle(pad + 2, y1 + 8, pad + 6, y2 - 8,
                                   fill=T.PRIMARY, outline="")
            draw_icon(c, "folder", T.PRIMARY if sel else T.MUTED,
                      pad + 22, (y1 + y2) // 2, 16)
            c.create_text(pad + 38, (y1 + y2) // 2, text=item, anchor="w",
                          font=T.F_BODY, fill=T.PRIMARY if sel else T.TEXT)
        total = 16 + len(self._items) * (self._row_h + self._gap)
        c.config(scrollregion=(0, 0, w, max(total, c.winfo_height())))

    def _on_wheel(self, e):
        sr = self.canvas.cget("scrollregion")
        total = float(sr.split()[3]) if sr else float(max(1, self.canvas.winfo_height()))
        first = self.canvas.yview()[0]
        self.canvas.yview_moveto(max(0.0, min(1.0, first - e.delta / max(1.0, total))))

    def _on_click(self, e):
        sr = self.canvas.cget("scrollregion")
        off = float(sr.split()[3]) * self.canvas.yview()[0] if sr else 0.0
        y = e.y + off - 8
        step = self._row_h + self._gap
        idx = int(y // step)
        if 0 <= idx < len(self._items) and y % step <= self._row_h:
            self._sel = (idx,)
            self._draw()
            self.event_generate("<<ListboxSelect>>")

    def insert(self, index, item):
        pos = len(self._items) if str(index) == "end" else int(index)
        self._items.insert(pos, str(item))
        self._draw()

    def delete(self, first, last=None):
        f = len(self._items) if str(first) == "end" else int(first)
        l = f if last is None else (len(self._items) if str(last) == "end" else int(last))
        del self._items[f:l + 1]
        self._sel = ()
        self._draw()

    def get(self, first, last=None):
        f = len(self._items) - 1 if str(first) == "end" else int(first)
        if f < 0 or f >= len(self._items):
            return "" if last is None else ()
        l = f if last is None else (len(self._items) - 1 if str(last) == "end" else int(last))
        return self._items[f] if last is None else tuple(self._items[f:l + 1])

    def curselection(self):
        return self._sel

    def size(self):
        return len(self._items)

    def selection_clear(self, *args):
        self._sel = ()
        self._draw()


class RoundEntry(tk.Frame):
    """圆角输入框:浅灰圆角底 + 无边框 Entry,聚焦时蓝色描边."""

    def __init__(self, parent, width=10, font=None, justify="center"):
        super().__init__(parent, bg=parent.cget("bg") or T.CARD,
                         bd=0, highlightthickness=0)
        self._wrap = round_panel(self, "#F8F9FA", T.BORDER, 10)
        self._wrap.pack(ipadx=8, ipady=5)
        self.entry = tk.Entry(self._wrap, width=width, font=font or (T.FONT, 11),
                              justify=justify,
                              relief="flat", bd=0, bg="#F8F9FA", fg=T.TEXT,
                              insertbackground=T.PRIMARY, highlightthickness=0)
        self.entry.pack()
        self.entry.bind("<FocusIn>", lambda e: self._border(T.PRIMARY))
        self.entry.bind("<FocusOut>", lambda e: self._border(T.BORDER))

    def _border(self, color):
        cv = getattr(self._wrap, "_round_cv", None)
        if cv is not None and cv.winfo_width() > 4:
            cv.delete("panelbg")
            round_rect(cv, 0, 0, cv.winfo_width() - 1, cv.winfo_height() - 1,
                       10, "#F8F9FA", color, 1, "panelbg")

    def get(self):
        return self.entry.get()

    def delete(self, *args):
        return self.entry.delete(*args)

    def insert(self, *args):
        return self.entry.insert(*args)


class RoundToggle(tk.Canvas):
    """圆角勾选开关,与 BooleanVar 双向同步."""

    def __init__(self, parent, text="", variable=None, font=None, width=172, height=32):
        super().__init__(parent, width=width, height=height,
                         bg=parent.cget("bg") or T.CARD,
                         highlightthickness=0, bd=0, cursor="hand2")
        self._text = text
        self._var = variable
        self._font = font or (T.FONT, 10)
        self._cw, self._ch = width, height
        self._hover = False
        if variable is not None:
            variable.trace_add("write", lambda *a: self._draw())
        self.bind("<Button-1>", lambda e: self._toggle())
        self.bind("<Enter>", lambda e: self._hover_on(True))
        self.bind("<Leave>", lambda e: self._hover_on(False))
        self._draw()

    def _toggle(self):
        if self._var is not None:
            self._var.set(not self._var.get())
        self._draw()

    def _hover_on(self, on):
        self._hover = on
        self._draw()

    def _draw(self):
        self.delete("all")
        on = bool(self._var.get()) if self._var is not None else False
        y1, y2 = (self._ch - 18) // 2, (self._ch + 18) // 2
        round_rect(self, 2, y1, 20, y2, 6,
                   T.PRIMARY if on else ("#FFFFFF" if self._hover else "#F8F9FA"),
                   T.PRIMARY if on else T.BORDER, 1)
        if on:
            draw_icon(self, "check", "#FFFFFF", 11, self._ch // 2, 12)
        self.create_text(30, self._ch // 2, text=self._text, anchor="w",
                         font=self._font, fill=T.PRIMARY if on else T.TEXT2)


class RoundCombo(tk.Canvas):
    """圆角下拉选择器:圆角胶囊 + 下拉箭头 + 圆角浮动列表."""

    def __init__(self, parent, values=(), width=54, height=30, font=None):
        super().__init__(parent, width=width, height=height,
                         bg=parent.cget("bg") or T.CARD,
                         highlightthickness=0, bd=0, cursor="hand2")
        self._values = list(values)
        self._value = self._values[0] if self._values else ""
        self._font = font or (T.FONT, 10, "bold")
        self._cw, self._ch = width, height
        self._pop = None
        self._offset = 0
        self.bind("<Configure>", lambda e: self._draw())
        self.bind("<Button-1>", lambda e: self._open())

    def get(self):
        return self._value

    def set(self, value):
        self._value = str(value)
        self._draw()

    def _draw(self):
        self.delete("all")
        w, h = self.winfo_width(), self.winfo_height()
        if w < 10:
            return
        round_rect(self, 1, 1, w - 2, h - 2, 10, T.CHIP, T.BORDER, 1)
        self.create_text((w - 20) // 2, h // 2, text=self._value, anchor="center",
                         font=self._font, fill=T.TEXT)
        self.create_polygon(w - 16, h // 2 - 2, w - 8, h // 2 - 2,
                            w - 12, h // 2 + 3, fill=T.TEXT2)

    def _open(self):
        if self._pop is not None or not self._values:
            return
        if self._value in self._values:
            self._offset = max(0, self._values.index(self._value) - 2)
        pop = tk.Toplevel(self)
        pop.overrideredirect(True)
        pop.configure(bg=T.BG)
        self._pop = pop
        vis = min(6, len(self._values))
        w = max(64, self.winfo_width())
        x = self.winfo_rootx()
        y = self.winfo_rooty() + self.winfo_height() + 2
        pop.geometry(f"{w}x{vis * 28 + 12}+{x}+{y}")
        cv = tk.Canvas(pop, bg=T.BG, highlightthickness=0, bd=0)
        cv.pack(fill="both", expand=True)

        def paint():
            cv.delete("all")
            pw = cv.winfo_width()
            for j in range(vis):
                idx = self._offset + j
                if idx >= len(self._values):
                    break
                y1 = 6 + j * 28
                sel = (self._values[idx] == self._value)
                round_rect(cv, 4, y1, pw - 4, y1 + 26, 8,
                           T.PRIMARY_LT if sel else T.CARD, None)
                cv.create_text(pw // 2, y1 + 13, text=self._values[idx], anchor="center",
                               font=(T.FONT, 10), fill=T.PRIMARY if sel else T.TEXT)

        def close(*args):
            if self._pop is pop:
                self._pop = None
                try:
                    pop.destroy()
                except tk.TclError:
                    pass

        def on_wheel(e):
            max_off = max(0, len(self._values) - vis)
            self._offset = max(0, min(max_off, self._offset - (1 if e.delta > 0 else -1)))
            paint()

        def on_click(e):
            idx = self._offset + int((e.y - 6) // 28)
            if 0 <= idx < len(self._values):
                self.set(self._values[idx])
            close()

        cv.bind("<Configure>", lambda e: paint())
        cv.bind("<Button-1>", on_click)
        cv.bind("<MouseWheel>", on_wheel)
        pop.bind("<FocusOut>", close)
        pop.bind("<Escape>", close)
        pop.focus_force()


class RoundBadge(tk.Canvas):
    """圆角状态胶囊,兼容 Label 的 config(text=, bg=, fg=)."""

    def __init__(self, parent, text="", bg="#EEF2F7", fg=T.TEXT2, font=None):
        super().__init__(parent, height=24, bg=parent.cget("bg") or T.CARD,
                         highlightthickness=0, bd=0)
        self._text, self._bg, self._fg = text, bg, fg
        self._font = font or T.F_LABEL
        self.bind("<Configure>", lambda e: self._draw())
        self._draw()

    def _draw(self):
        self.delete("all")
        w = max(58, 30 + len(self._text) * 11)
        self.configure(width=w)
        round_rect(self, 0, 0, w - 1, 23, 10, self._bg, None)
        self.create_text(w // 2, 12, text=self._text, font=self._font, fill=self._fg)

    def config(self, **kw):
        changed = False
        for k in ("text", "bg", "fg"):
            if k in kw:
                setattr(self, "_" + k, kw.pop(k))
                changed = True
        if kw:
            super().config(**kw)
        if changed:
            self._draw()


def card(parent) -> tk.Frame:
    """圆角矩形白底卡片."""
    return round_panel(parent, T.CARD, T.BORDER, 18)


def icon_chip(parent, icon, icon_bg, icon_color, size=34, icon_size=20, **pack_kw):
    """圆角图标底块:透明 Canvas 上画圆角色块,再叠图标."""
    parent_bg = parent.cget("bg") or T.CARD
    cv = tk.Canvas(parent, width=size, height=size, bg=parent_bg, highlightthickness=0)
    round_rect(cv, 0, 0, size - 1, size - 1, 12, icon_bg, None)
    draw_icon(cv, icon, icon_color, size / 2, size / 2, icon_size)
    cv.pack(**pack_kw)
    return cv


def card_head(parent, icon, icon_bg, icon_color, title, subtitle=""):
    """统一圆角卡片标题:圆角图标底 + 标题 + 副标题."""
    row = tk.Frame(parent, bg=T.CARD)
    row.pack(fill="x", padx=16, pady=(14, 10))
    icon_chip(row, icon, icon_bg, icon_color, 30, 16, side="left", padx=(0, 10))
    tx = tk.Frame(row, bg=T.CARD)
    tx.pack(side="left", fill="x", expand=True)
    tk.Label(tx, text=title, font=(T.FONT, 12, "bold"), fg=T.TEXT, bg=T.CARD).pack(anchor="w")
    if subtitle:
        tk.Label(tx, text=subtitle, font=T.F_TINY, fg=T.MUTED, bg=T.CARD).pack(anchor="w")
    return row


class AppDialog(tk.Toplevel):
    """统一圆角卡片风格弹窗:标题栏 + 图标徽章 + 自定义内容 + 圆角按钮.

    用法:
        d = AppDialog(root, "标题", kind="info")
        d.add_text("内容")
        d.add_button("确定", d.close, primary=True)
        d.show()
    """

    KIND = {
        "info":    ("bell",  T.PRIMARY, T.PRIMARY_LT),
        "success": ("check", T.SUCCESS, T.SUCCESS_LT),
        "warning": ("clock", "#E09F00", T.WARN_LT),
        "error":   ("help",  T.DANGER,  T.DANGER_LT),
        "confirm": ("help",  T.PRIMARY, T.PRIMARY_LT),
    }

    def __init__(self, parent, title, kind="info", width=420):
        super().__init__(parent)
        self.title(title)
        self.transient(parent)
        self.resizable(False, False)
        self.configure(bg=T.BG)
        self.withdraw()
        self._width = width
        self._result = None
        icon, color, bg = self.KIND.get(kind, self.KIND["info"])

        outer = tk.Frame(self, bg=T.BG)
        outer.pack(fill="both", expand=True)

        panel = round_panel(outer, T.CARD, T.BORDER, 18)
        panel.pack(fill="both", expand=True, padx=1, pady=1)

        # 标题行
        head = tk.Frame(panel, bg=T.CARD)
        head.pack(fill="x", padx=20, pady=(18, 10))
        icon_chip(head, icon, bg, color, 38, 20, side="left", padx=(0, 12))
        tx = tk.Frame(head, bg=T.CARD)
        tx.pack(side="left", fill="x", expand=True)
        tk.Label(tx, text=title, font=(T.FONT, 13, "bold"), fg=T.TEXT,
                 bg=T.CARD, anchor="w").pack(fill="x")
        self._subtitle = tk.Label(tx, text="", font=T.F_TINY, fg=T.MUTED,
                                  bg=T.CARD, anchor="w")
        self._subtitle.pack(fill="x")

        # 分隔线
        sep = tk.Frame(panel, bg=T.DIVIDER, height=1)
        sep.pack(fill="x", padx=20)

        self.body = tk.Frame(panel, bg=T.CARD)
        self.body.pack(fill="both", expand=True, padx=20, pady=(14, 10))

        self._btnbar = tk.Frame(panel, bg=T.CARD)
        self._btnbar.pack(fill="x", padx=20, pady=(4, 18))
        self.bind("<Escape>", lambda e: self.close())

    def set_subtitle(self, text):
        self._subtitle.config(text=text)

    def add_text(self, text, color=T.TEXT2):
        tk.Label(self.body, text=text, font=T.F_BODY, fg=color, bg=T.CARD,
                 justify="left", anchor="w", wraplength=self._width - 64).pack(fill="x")
        return self.body

    def add_entry(self, label, default="", width=22, label_width=10):
        """统一风格的输入行:浅灰圆润底 + 细描边."""
        row = tk.Frame(self.body, bg=T.CARD)
        row.pack(fill="x", pady=4)
        tk.Label(row, text=label, font=T.F_LABEL, fg=T.TEXT2, bg=T.CARD,
                 width=label_width, anchor="e").pack(side="left", padx=(0, 10))
        ent = tk.Entry(row, font=T.F_BODY, width=width, relief="flat",
                       bg=T.CHIP, fg=T.TEXT, insertbackground=T.PRIMARY,
                       bd=0, highlightthickness=1, highlightbackground=T.BORDER,
                       highlightcolor=T.PRIMARY)
        ent.pack(side="left", ipady=4)
        ent.insert(0, default)
        return ent

    def add_combo(self, label, values, default="", width=18, label_width=10):
        row = tk.Frame(self.body, bg=T.CARD)
        row.pack(fill="x", pady=4)
        tk.Label(row, text=label, font=T.F_LABEL, fg=T.TEXT2, bg=T.CARD,
                 width=label_width, anchor="e").pack(side="left", padx=(0, 10))
        cb = ttk.Combobox(row, values=values, width=width, state="readonly")
        cb.set(default)
        cb.pack(side="left")
        return cb

    def add_note(self, text):
        tk.Label(self.body, text=text, font=T.F_TINY, fg=T.MUTED, bg=T.CARD,
                 anchor="w", justify="left", wraplength=self._width - 64).pack(fill="x", pady=(8, 0))

    def add_scroll_text(self, text, height=12):
        """统一风格的可滚动清单区域(用于较长的结果列表)."""
        box = tk.Frame(self.body, bg=T.CHIP, highlightthickness=1,
                       highlightbackground=T.BORDER)
        box.pack(fill="both", expand=True)
        inner = tk.Frame(box, bg=T.CHIP)
        inner.pack(fill="both", expand=True, padx=(10, 2), pady=8)
        txt = tk.Text(inner, font=T.F_TINY, bg=T.CHIP, fg=T.TEXT2,
                      relief="flat", wrap="none", height=height,
                      highlightthickness=0)
        txt.pack(side="left", fill="both", expand=True)
        sb = RoundScrollbar(inner, command=txt.yview)
        sb.pack(side="right", fill="y", padx=(4, 0))
        txt.config(yscrollcommand=sb.set)
        txt.insert("1.0", text)
        txt.config(state="disabled")
        return txt

    def add_button(self, text, command=None, primary=False, width=88):
        if primary:
            return RoundedButton(self._btnbar, text, command or self.close,
                                 bg=T.PRIMARY, width=width, height=34).pack(side="right", padx=(8, 0))
        return RoundedButton(self._btnbar, text, command or self.close,
                             bg="#EEF2F7", fg=T.TEXT2, hover_bg="#D9E2EE",
                             outline="#CCD5E0", width=width, height=34).pack(side="right", padx=(8, 0))

    def close(self, result=None):
        self._result = result
        self.destroy()

    def show(self):
        """居中显示并等待关闭,返回结果值."""
        self.update_idletasks()
        w, h = self.winfo_reqwidth(), self.winfo_reqheight()
        pw = self.master.winfo_width() or 1280
        ph = self.master.winfo_height() or 800
        x = self.master.winfo_rootx() + max(0, (pw - w) // 2)
        y = self.master.winfo_rooty() + max(0, (ph - h) // 2)
        self.geometry(f"+{x}+{y}")
        self.deiconify()
        self.grab_set()
        self.wait_window()
        return self._result


def app_msg(parent, title, text, kind="info", confirm=False):
    """风格统一的消息框,替代系统 messagebox. confirm=True 时返回 True/False."""
    d = AppDialog(parent, title, kind=("confirm" if confirm else kind))
    d.add_text(text)
    if confirm:
        d.add_button("取消", lambda: d.close(False))
        d.add_button("确定", lambda: d.close(True), primary=True)
        return bool(d.show())
    d.add_button("知道了", lambda: d.close(), primary=True)
    d.show()
    return True


def page_header(parent, title, subtitle=""):
    head = tk.Frame(parent, bg=T.BG)
    head.pack(fill="x", pady=(0, 8))
    if title:
        tk.Label(head, text=title, font=T.F_PAGE, fg=T.TEXT, bg=T.BG).pack(anchor="w")
    if subtitle:
        tk.Label(head, text=subtitle, font=T.F_SUB, fg=T.MUTED, bg=T.BG).pack(anchor="w")


def kpi_card(parent, label, value, unit, trend, icon, icon_bg, icon_color,
             trend_color=T.SUCCESS, width=None):
    c = card(parent)
    c.pack(side="left", fill="both", expand=True, padx=(0, 12))
    pad = 16
    top = tk.Frame(c, bg=T.CARD)
    top.pack(fill="x", padx=pad, pady=(14, 0))
    tk.Label(top, text=label, font=T.F_LABEL, fg=T.TEXT2, bg=T.CARD).pack(side="left")
    icon_chip(top, icon, icon_bg, icon_color, 34, 20, side="right")
    mid = tk.Frame(c, bg=T.CARD)
    mid.pack(fill="x", padx=pad, pady=(10, 0))
    val_lbl = tk.Label(mid, text=value, font=T.F_KPI, fg=T.TEXT, bg=T.CARD)
    val_lbl.pack(side="left")
    tk.Label(mid, text=unit, font=T.F_LABEL, fg=T.MUTED, bg=T.CARD).pack(side="left", padx=(4, 0), pady=(8, 0))
    trend_lbl = tk.Label(c, text=trend, font=T.F_TINY, fg=trend_color, bg=T.CARD)
    trend_lbl.pack(anchor="w", padx=pad, pady=(4, 14))
    # 保存直接引用: card() 内含圆角背景 Canvas, winfo_children() 索引会偏移,
    # 刷新数值时不能再用固定下标定位标签.
    c._kpi_val = val_lbl
    c._kpi_trend = trend_lbl
    return c


# ------------------------------------------------------------------
# 主应用
# ------------------------------------------------------------------
class ConfigApp:
    PAGES = [
        ("dashboard", "dashboard", "仪表盘"),
        ("photos", "photos", "照片整理"),
        ("logs", "logs", "运行日志"),
        ("settings", "settings", "配置"),
    ]

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("ly-OA 收料单日报工具")
        self.root.geometry("1280x800")
        self.root.minsize(1080, 680)
        self.root.configure(bg=T.BG)

        self.cfg_path = base_dir() / "config.ini"
        self.cp = configparser.ConfigParser()
        self._load_config()

        self._running_proc: subprocess.Popen | None = None
        self._running_busy = False      # 汇总等无子进程任务的占用标志
        self._running_lock = threading.Lock()
        self._run_cache_sig = None
        self._run_cache: list[dict] = []
        self._run_log_cache = _BoundedCache(maxsize=64)
        self._daily_rows_cache = _BoundedCache(maxsize=256)
        self._pending_seq = 0
        self._task_cache: tuple[float, bool] = (0.0, False)
        self._task_querying = threading.Event()
        self._current_page = "dashboard"
        self._nav_items: dict[str, NavItem] = {}
        self._pages: dict[str, tk.Frame] = {}

        # 运行相关按钮引用
        self.run_btns: list = []

        self._init_style()
        self._build_ui()
        self._set_status("就绪", "idle")
        self.show_page("dashboard")
        threading.Thread(target=self._prefetch_task_status, daemon=True).start()

    # ---------------- 配置读取 ----------------
    def _load_config(self) -> None:
        if self.cfg_path.exists():
            self.cp.read(self.cfg_path, encoding="utf-8")
        else:
            self._create_default_config()

    def _create_default_config(self) -> None:
        # 优先使用真实业务模板;只有该模板不存在时才退回仓库附带的空白示例模板
        real_tpl = base_dir() / "参考模板" / "华美石膏填埋日统计表0809.xlsx"
        ref = ("./参考模板/华美石膏填埋日统计表0809.xlsx" if real_tpl.exists()
               else "./参考模板/固废填埋日统计表0809.xlsx")
        self.cp["paths"] = {
            "reference_xlsx": ref,
            "template": "./template.json",
            "log_dir": "./logs",
            "input_roots": "./环保车间, ./六车间",
            "photo_dirs": "",
        }
        self.cp["ocr"] = {"confidence_threshold": "0.85", "workers": "8"}
        self.cp["driver"] = {"default_driver_name": ""}
        self.cp["gui"] = {"auto_open_excel": "true"}

    def _init_style(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        self.root.option_add("*Font", (T.FONT, 9))
        style.configure("TEntry", padding=(6, 4))
        style.configure("TCombobox", padding=(4, 3))
        style.configure("TCheckbutton", font=(T.FONT, 10), background=T.CARD)
        style.configure("Treeview", font=(T.FONT, 9), rowheight=30,
                        background=T.CARD, fieldbackground=T.CARD, foreground=T.TEXT)
        style.configure("Treeview.Heading", font=(T.FONT, 9, "bold"),
                        background="#F8F9FA", foreground=T.TEXT2)
        style.map("Treeview", background=[("selected", T.PRIMARY_LT)])
        style.configure("TScrollbar", background="#E8EAED")

    def _rbtn(self, parent, text, command, kind="ghost", width=110, height=34):
        """创建统一风格的圆角按钮."""
        if kind == "primary":
            return RoundedButton(parent, text, command, bg=T.PRIMARY, fg="#FFFFFF",
                                 width=width, height=height, font=T.F_LABEL)
        if kind == "success":
            return RoundedButton(parent, text, command, bg=T.SUCCESS, fg="#FFFFFF",
                                 width=width, height=height, font=T.F_LABEL)
        if kind == "danger":
            return RoundedButton(parent, text, command, bg=T.DANGER, fg="#FFFFFF",
                                 width=width, height=height, font=T.F_LABEL)
        return RoundedButton(parent, text, command, bg="#EEF2F7", fg=T.TEXT2,
                             hover_bg="#D9E2EE", outline="#CCD5E0",
                             width=width, height=height, font=T.F_LABEL)

    # ---------------- 骨架 ----------------
    def _build_ui(self) -> None:
        # 左侧导航
        self.sidebar = tk.Frame(self.root, bg=T.SIDEBAR, width=230)
        self.sidebar.pack(side="left", fill="y")
        self.sidebar.pack_propagate(False)

        # Logo
        brand = tk.Frame(self.sidebar, bg=T.SIDEBAR)
        brand.pack(fill="x", padx=16, pady=(22, 26))
        logo = tk.Canvas(brand, width=34, height=34, bg=T.SIDEBAR, highlightthickness=0)
        round_rect(logo, 0, 0, 33, 33, 12, T.PRIMARY, None)
        draw_icon(logo, "check", "#FFFFFF", 17, 17, 22)
        logo.pack(side="left")
        bx = tk.Frame(brand, bg=T.SIDEBAR)
        bx.pack(side="left", padx=(10, 0))
        tk.Label(bx, text="ly-OA", font=(T.FONT, 15, "bold"), fg=T.TEXT, bg=T.SIDEBAR).pack(anchor="w")
        tk.Label(bx, text="收料单日报工具", font=T.F_TINY, fg=T.MUTED, bg=T.SIDEBAR).pack(anchor="w")

        tk.Label(self.sidebar, text="工作空间", font=(T.FONT, 8), fg=T.MUTED,
                 bg=T.SIDEBAR).pack(anchor="w", padx=28, pady=(0, 8))

        nav_wrap = tk.Frame(self.sidebar, bg=T.SIDEBAR)
        nav_wrap.pack(fill="x", padx=11)
        for key, icon, label in self.PAGES:
            item = NavItem(nav_wrap, key, icon, label, lambda k=key: self.show_page(k))
            item.pack(fill="x", pady=2)
            self._nav_items[key] = item

        # 侧边栏底部状态
        foot = tk.Frame(self.sidebar, bg=T.SIDEBAR)
        foot.pack(side="bottom", fill="x", padx=16, pady=16)
        self.side_status = tk.Label(foot, text="● 就绪", font=(T.FONT, 9),
                                    fg=T.SUCCESS, bg=T.SIDEBAR, anchor="w")
        self.side_status.pack(fill="x")

        # 右侧主区域
        self.main = tk.Frame(self.root, bg=T.BG)
        self.main.pack(side="right", fill="both", expand=True)

        # 顶栏
        self.topbar = tk.Frame(self.main, bg=T.CARD, height=76)
        self.topbar.pack(fill="x")
        self.topbar.pack_propagate(False)
        self.tb_title = tk.Label(self.topbar, text="仪表盘", font=T.F_TITLE, fg=T.TEXT, bg=T.CARD)
        self.tb_title.pack(side="left", padx=(32, 0))
        tbr = tk.Frame(self.topbar, bg=T.CARD)
        tbr.pack(side="right", padx=(0, 32))
        _today = date.today()
        _week = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"][_today.weekday()]
        tk.Label(tbr, text=f"{_today.year}年{_today.month}月{_today.day}日 {_week}",
                 font=T.F_SUB, fg=T.MUTED, bg=T.CARD).pack(side="left", padx=(0, 16))
        # 顶栏只保留标题与日期;状态显示在左下角侧边栏.
        self.status_lbl = None
        self.tb_run_btn = None
        self._run_exit_codes: dict[str, int] = {}
        self._run_log_offset: dict[str, int] = {}

        # 内容容器
        self.content = tk.Frame(self.main, bg=T.BG)
        self.content.pack(fill="both", expand=True)

        # 构建各页面(全部先创建,切换时 raise)
        self._build_dashboard()
        self._build_photos()
        self._build_logs()
        self._build_settings()

    def show_page(self, key: str) -> None:
        self._current_page = key
        for k, item in self._nav_items.items():
            item.set_active(k == key)
        titles = {k: label for k, _, label in self.PAGES}
        self.tb_title.config(text=titles.get(key, "仪表盘"))
        for k, f in self._pages.items():
            if k == key:
                f.tkraise()
            else:
                f.place_forget()
        self._pages[key].place(x=0, y=0, relwidth=1, relheight=1)
        # 页面进入时刷新数据
        refresh = {
            "dashboard": self._refresh_dashboard,
            "photos": self._refresh_photos,
            "logs": self._refresh_logs,
            "settings": self._refresh_settings,
        }.get(key)
        if refresh:
            refresh()

    def _set_status(self, text: str, kind: str = "idle") -> None:
        bg, fg = STATUS_COLORS.get(kind, STATUS_COLORS["idle"])
        if getattr(self, "status_lbl", None) is not None:
            self.status_lbl.config(text=f"● {text}", fg=fg, bg=bg)
        self.side_status.config(text=f"● {text}", fg=fg)

    # ---------------- 通用数据读取 ----------------
    def _input_roots(self) -> list[Path]:
        try:
            raw = self.cp["paths"].get("input_roots", "")
        except (KeyError, configparser.Error):
            return []
        out = []
        for part in raw.split(","):
            part = part.strip()
            if not part:
                continue
            p = Path(part)
            out.append(p if p.is_absolute() else base_dir() / p)
        return out

    def _photo_dirs(self) -> list[Path]:
        """照片整理页自选文件夹(与数据源 input_roots 完全独立)."""
        try:
            raw = self.cp["paths"].get("photo_dirs", "")
        except (KeyError, configparser.Error):
            return []
        out = []
        for part in raw.split(","):
            part = part.strip()
            if not part:
                continue
            p = Path(part)
            out.append(p if p.is_absolute() else base_dir() / p)
        return out

    def _save_photo_dirs(self, dirs: list[Path]) -> None:
        try:
            if "paths" not in self.cp:
                self.cp["paths"] = {}
            self.cp["paths"]["photo_dirs"] = ", ".join(str(d) for d in dirs)
            self.cfg_path.parent.mkdir(parents=True, exist_ok=True)
            with self.cfg_path.open("w", encoding="utf-8") as f:
                self.cp.write(f)
        except Exception:
            pass

    def _log_files(self) -> list[Path]:
        raw = self.cp["paths"].get("log_dir", "./logs")
        p = Path(raw)
        log_dir = p if p.is_absolute() else base_dir() / p
        if not log_dir.exists():
            return []
        return sorted(log_dir.glob("ly-oa_*.log"), reverse=True)

    def _all_runs(self) -> list[dict]:
        """按日志文件签名缓存解析结果，避免仪表盘刷新/窗口缩放反复读全部历史日志。"""
        files = self._log_files()
        sig = log_files_signature(files)
        if sig != self._run_cache_sig:
            self._run_cache = parse_all_runs(files)
            self._run_cache_sig = sig
        return list(self._run_cache)

    # ==============================================================
    # 页面 1:仪表盘
    # ==============================================================
    def _build_dashboard(self) -> None:
        p = tk.Frame(self.content, bg=T.BG)
        self._pages["dashboard"] = p
        wrap = tk.Frame(p, bg=T.BG)
        wrap.pack(fill="both", expand=True, padx=32, pady=24)

        page_header(wrap, "", "识别任务概览 · 数据来自本地运行日志")

        # KPI 行
        kpi_row = tk.Frame(wrap, bg=T.BG)
        kpi_row.pack(fill="x", pady=(8, 18))
        self.kpi_wait = kpi_card(kpi_row, "待识别照片", "—", "张", "检查上一天文件夹的未识别照片",
                                 "kpi_wait", T.PRIMARY_LT, T.PRIMARY)
        self.kpi_ok = kpi_card(kpi_row, "上次成功识别", "—", "份", "—",
                               "check_circle", T.SUCCESS_LT, T.SUCCESS)
        self.kpi_task = kpi_card(kpi_row, "定时任务", "—", "", "—",
                                 "clock", T.WARN_LT, T.WARN, T.WARN)
        self.kpi_ws = kpi_card(kpi_row, "数据源车间", "—", "个", "—",
                               "folder", T.DANGER_LT, T.DANGER)

        # 中部:柱状图 + 快捷操作
        mid = tk.Frame(wrap, bg=T.BG)
        mid.pack(fill="both", expand=True, pady=(0, 18))

        chart_card = card(mid)
        chart_card.pack(side="left", fill="both", expand=True, padx=(0, 12))
        ch = tk.Frame(chart_card, bg=T.CARD)
        ch.pack(fill="x", padx=18, pady=(16, 0))
        tk.Label(ch, text="近 7 日识别量", font=(T.FONT, 12, "bold"), fg=T.TEXT, bg=T.CARD).pack(side="left")
        lg = tk.Frame(ch, bg=T.CARD)
        lg.pack(side="right")
        tk.Label(lg, text="■", fg=T.PRIMARY, bg=T.CARD, font=(T.FONT, 10)).pack(side="left")
        tk.Label(lg, text="成功", font=T.F_TINY, fg=T.MUTED, bg=T.CARD).pack(side="left", padx=(2, 8))
        tk.Label(lg, text="■", fg="#D2E3FC", bg=T.CARD, font=(T.FONT, 10)).pack(side="left")
        tk.Label(lg, text="标黄", font=T.F_TINY, fg=T.MUTED, bg=T.CARD).pack(side="left", padx=(2, 0))
        self.chart_canvas = tk.Canvas(chart_card, bg=T.CARD, highlightthickness=0)
        self.chart_canvas.pack(fill="both", expand=True, padx=18, pady=12)
        self.chart_canvas.bind("<Configure>", lambda e: self._draw_chart())

        quick_card = card(mid)
        quick_card.pack(side="right", fill="y", padx=(0, 0), ipady=0)
        quick_card.configure(width=330)
        tk.Label(quick_card, text="快捷操作", font=(T.FONT, 12, "bold"),
                 fg=T.TEXT, bg=T.CARD).pack(anchor="w", padx=18, pady=(16, 10))
        self.dash_btns = []
        for icon, icbg, icfg, name, desc, cmd in [
            ("play", T.SUCCESS_LT, T.SUCCESS, "跑昨天", "识别昨天的收料单", self._run_yesterday),
            ("bolt", T.PRIMARY_LT, T.PRIMARY, "跑指定日期", "输入日期,扫描全部车间", self._run_selected_day),
            ("download", T.WARN_LT, T.WARN, "生成汇总表", "按时间段统计车数与净重", self._generate_summary),
        ]:
            self._quick_action(quick_card, icon, icbg, icfg, name, desc, cmd)

        # 底部"最近日报记录"卡片已按需求移除;运行日志请从左侧导航进入.

    def _quick_action(self, parent, icon, icbg, icfg, name, desc, cmd):
        row = round_panel(parent, T.CHIP, None, 14)
        row.pack(fill="x", padx=14, pady=4, ipady=6)
        ic = icon_chip(row, icon, icbg, icfg, 34, 18, side="left", padx=(10, 8))
        tx = tk.Frame(row, bg=T.CHIP)
        tx.pack(side="left", fill="x", expand=True)
        tk.Label(tx, text=name, font=(T.FONT, 10, "bold"), fg=T.TEXT, bg=T.CHIP).pack(anchor="w")
        tk.Label(tx, text=desc, font=T.F_TINY, fg=T.MUTED, bg=T.CHIP).pack(anchor="w")
        arrow = tk.Canvas(row, width=18, height=18, bg=T.CHIP, highlightthickness=0)
        arrow.pack(side="right", padx=(0, 10))
        draw_icon(arrow, "chevron", T.MUTED, 9, 9, 16)
        row.bind("<Button-1>", lambda e: self._run_guarded(cmd))
        for child in [ic, tx, arrow]:
            child.bind("<Button-1>", lambda e: self._run_guarded(cmd))

    def _goto_logs(self):
        self.show_page("logs")

    def _draw_chart(self, runs: list[dict] | None = None) -> None:
        c = self.chart_canvas
        c.delete("all")
        w = c.winfo_width()
        h = c.winfo_height()
        if w < 40 or h < 40:
            return
        if runs is None:
            runs = self._all_runs()
        # 近 7 天日期与统计
        days = []
        today = date.today()
        for i in range(6, -1, -1):
            d = today - timedelta(days=i)
            days.append(d)
        ok_by = {d.isoformat(): 0 for d in days}
        yellow_by = {d.isoformat(): 0 for d in days}
        for r in runs:
            ds = r.get("date", "")
            if ds in ok_by:
                try:
                    ok_by[ds] += int(r.get("ok", 0) or 0)
                    yellow_by[ds] += int(r.get("yellow", 0) or 0)
                except ValueError:
                    pass
        vals = [ok_by[d.isoformat()] for d in days]
        yellows = [yellow_by[d.isoformat()] for d in days]
        mx = max(vals + yellows + [1])
        base_y = h - 24
        top_y = 12
        plot_h = base_y - top_y
        n = len(days)
        group_w = (w - 40) / n
        bar_w = min(22, group_w * 0.32)
        for i, d in enumerate(days):
            cx = 20 + group_w * i + group_w / 2
            oh = (vals[i] / mx) * plot_h if vals[i] else 0
            yh = (yellows[i] / mx) * plot_h if yellows[i] else 0
            if oh > 0:
                c.create_rectangle(cx - bar_w - 2, base_y - oh, cx - 2, base_y,
                                   fill=T.PRIMARY, outline="")
            if yh > 0:
                c.create_rectangle(cx + 2, base_y - yh, cx + bar_w + 2, base_y,
                                   fill="#D2E3FC", outline="")
            c.create_text(cx, h - 10, text=f"{d.month}/{d.day}",
                          font=T.F_TINY, fill=T.MUTED)
        c.create_line(20, base_y, w - 20, base_y, fill=T.BORDER)

    def _daily_data_rows(self, day_dir: Path) -> int:
        """日报 xlsx 里已写入的照片行数(第 3 行到"合计"行之间、A 列为序号的行).

        程序每次跑某天都会重建日报,每张照片写一行(识别失败也写空行),
        所以行数 = 上次识别时的照片数。人工补录/清除超链接不影响行数。
        """
        try:
            from openpyxl import load_workbook
        except ImportError:
            return 0
        xlsx_files = [f for f in sorted(day_dir.glob("*.xlsx"))
                      if not f.name.startswith("~$") and ".bak." not in f.name]
        if not xlsx_files:
            return 0
        best = 0
        for x in xlsx_files:
            try:
                st = x.stat()
                key = (str(x.resolve()), st.st_mtime_ns, st.st_size)
                cached, hit = self._daily_rows_cache.lookup(key)
                if hit:
                    best = max(best, cached)
                    continue
                wb = load_workbook(x, read_only=True, data_only=True)
                try:
                    ws = wb.active
                    total_row = None
                    rows = 0
                    for r, row in enumerate(ws.iter_rows(min_row=3, max_col=1,
                                                         values_only=True), start=3):
                        v = row[0] if row else None
                        if isinstance(v, str) and "合计" in v:
                            total_row = r
                            break
                        if isinstance(v, (int, float)) or (
                                isinstance(v, str) and v.strip().isdigit()):
                            rows += 1
                    # 没有"合计"行时,读到的都是数据行
                    if total_row is not None and rows > total_row - 3:
                        rows = total_row - 3
                finally:
                    wb.close()
                self._daily_rows_cache.store(key, rows)
                best = max(best, rows)
            except Exception:
                continue
        return best

    def _pending_yesterday(self) -> tuple[int, str]:
        """检查上一天文件夹中"有照片但还没进日报"的张数.

        只检查 config.ini 的 input_roots 下、目录名能解析成昨天日期的文件夹;
        判定:照片数 - 日报数据行数,差值为尚未识别的照片(日报不存在则全部算待识别)。
        """
        target = date.today() - timedelta(days=1)
        pending = 0
        checked: list[str] = []
        missing: list[str] = []
        for root in self._input_roots():
            if not root.exists():
                missing.append(root.name)
                continue
            day_dirs = [d for d in sorted(root.iterdir())
                        if d.is_dir() and _parse_dir_date(d.name) == target]
            if not day_dirs:
                missing.append(root.name)
                continue
            for d in day_dirs:
                photos = [f for f in d.iterdir()
                          if f.is_file() and f.suffix.lower() in IMG_SUFFIXES]
                if not photos:
                    continue
                pending += max(0, len(photos) - self._daily_data_rows(d))
                checked.append(root.name)
        label = f"{target.month}/{target.day} 上一天文件夹"
        if not checked:
            return 0, f"{label} · 未找到 {'/'.join(missing) or '日期文件夹'}"
        return pending, f"{label} · {'/'.join(checked)}"

    def _refresh_pending_async(self) -> None:
        """后台检查待识别照片，避免主线程逐个打开 xlsx 卡住界面。"""
        self._pending_seq += 1
        seq = self._pending_seq
        self._set_kpi(self.kpi_wait, "…")

        def worker():
            try:
                pending, trend = self._pending_yesterday()
                self.root.after(0, lambda: self._pending_done(seq, pending, trend))
            except Exception as e:
                try:
                    self.root.after(0, lambda: self._pending_done(seq, 0, f"检查失败: {e}"))
                except Exception:
                    pass

        threading.Thread(target=worker, daemon=True).start()

    def _pending_done(self, seq: int, pending: int, trend: str) -> None:
        if seq != self._pending_seq:
            return
        self._set_kpi(self.kpi_wait, str(pending))
        self._set_kpi_trend(self.kpi_wait, trend)

    def _refresh_dashboard(self) -> None:
        runs = self._all_runs()
        roots = self._input_roots()

        # 待识别照片:后台只检查上一天(今天-1)各车间的日期文件夹
        self._refresh_pending_async()

        # 上次运行
        if runs:
            last = runs[0]
            ok = last.get("ok", "?")
            fail = last.get("fail", "?")
            yellow = last.get("yellow", "?")
            self._set_kpi(self.kpi_ok, str(ok))
            self._set_kpi_trend(self.kpi_ok, f"失败 {fail} · 标黄 {yellow} · {last.get('date','')}")
        else:
            self._set_kpi(self.kpi_ok, "—")
            self._set_kpi_trend(self.kpi_ok, "暂无运行记录")

        # 定时任务
        try:
            exists = self._task_exists()
        except Exception:
            exists = False
        self._set_kpi(self.kpi_task, "已启用" if exists else "未启用", is_text=True)
        self._set_kpi_trend(self.kpi_task, "每日自动运行" if exists else "尚未设置")

        # 数据源
        self._set_kpi(self.kpi_ws, str(len(roots)))
        self._set_kpi_trend(self.kpi_ws, " · ".join(r.name for r in roots[:2]) or "未配置")

        # 最近日报表格已移除,仅刷新图表(复用上面的 runs)
        self._draw_chart(runs)

    def _set_kpi(self, card_widget, value, is_text=False):
        val_lbl = getattr(card_widget, "_kpi_val", None)
        if val_lbl is None:
            return
        val_lbl.config(text=value,
                       font=T.F_KPI if not is_text else (T.FONT, 15, "bold"))

    def _set_kpi_trend(self, card_widget, text):
        trend_lbl = getattr(card_widget, "_kpi_trend", None)
        if trend_lbl is not None:
            trend_lbl.config(text=text)

    # ==============================================================
    # 页面 2:照片整理
    # ==============================================================
    def _build_photos(self) -> None:
        p = tk.Frame(self.content, bg=T.BG)
        self._pages["photos"] = p
        wrap = tk.Frame(p, bg=T.BG)
        wrap.pack(fill="both", expand=True, padx=32, pady=24)
        page_header(wrap, "", "按日期整理根目录散放照片;核对日期检查已归档文件夹,不对应的照片自动归位")

        # 顶部工具条:选择文件夹 / 按日期整理 / 核对日期
        bar = tk.Frame(wrap, bg=T.BG)
        bar.pack(fill="x", pady=(8, 12))
        self._rbtn(bar, "＋ 选择文件夹", self._choose_photo_dir, "ghost", width=124, height=32).pack(side="left", padx=(0, 8))
        self.photo_organize_btn = self._rbtn(bar, "按日期整理", self._photo_organize_by_date,
                                             "primary", width=118, height=32)
        self.photo_organize_btn.pack(side="left", padx=(0, 6))
        self.photo_check_btn = self._rbtn(bar, "核对日期", self._photo_check_dates,
                                          "ghost", width=104, height=32)
        self.photo_check_btn.pack(side="left", padx=(0, 6))
        self.photo_info = tk.Label(bar, text="", font=T.F_LABEL, fg=T.MUTED, bg=T.BG)
        self.photo_info.pack(side="right")
        self.next_thumb_btn = self._rbtn(
            bar, "下一页 ▶", self._next_thumb_page, "ghost", width=82, height=30)
        self.next_thumb_btn.pack(side="right", padx=(0, 8))
        self.prev_thumb_btn = self._rbtn(
            bar, "◀ 上一页", self._prev_thumb_page, "ghost", width=82, height=30)
        self.prev_thumb_btn.pack(side="right", padx=(0, 6))

        # 主体:左侧目录树 + 右侧缩略图
        body = tk.Frame(wrap, bg=T.BG)
        body.pack(fill="both", expand=True)

        tree_card = card(body)
        tree_card.pack(side="left", fill="y", padx=(0, 12))
        tree_card.configure(width=260)
        th = tk.Frame(tree_card, bg=T.CARD)
        th.pack(fill="x", padx=14, pady=(14, 8))
        tk.Label(th, text="我的文件夹", font=(T.FONT, 11, "bold"),
                 fg=T.TEXT, bg=T.CARD).pack(side="left")
        self._rbtn(th, "移除", self._remove_photo_dir, "ghost", width=52, height=24).pack(side="right")
        tree_wrap = tk.Frame(tree_card, bg=T.CARD)
        tree_wrap.pack(fill="both", expand=True, padx=10, pady=(0, 14))
        self.dir_tree = ttk.Treeview(tree_wrap, show="tree", height=18)
        self.dir_tree.pack(side="left", fill="both", expand=True)
        sb = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.dir_tree.yview)
        sb.pack(side="right", fill="y")
        self.dir_tree.config(yscrollcommand=sb.set)
        self.dir_tree.bind("<<TreeviewSelect>>", self._on_dir_selected)

        grid_card = card(body)
        grid_card.pack(side="right", fill="both", expand=True)
        self.photo_canvas = tk.Canvas(grid_card, bg=T.CARD, highlightthickness=0)
        self.photo_canvas.pack(fill="both", expand=True, padx=8, pady=8)
        self.photo_canvas.bind("<Configure>", lambda e: self._render_thumbs())
        self._photo_files: list[Path] = []
        self._photo_files_version = 0
        self._thumb_refs = _BoundedCache(maxsize=160)  # 防止 PhotoImage 被回收且有上限
        self._thumb_pil_cache = _BoundedCache(maxsize=96)
        self._thumb_page = 0
        self._thumb_render_key = None
        self._thumb_gen = 0
        self._current_dir: Path | None = None

    def _choose_photo_dir(self) -> None:
        """由用户自行选择要整理的照片文件夹,不读取数据源目录."""
        chosen = filedialog.askdirectory(title="选择要整理的照片文件夹")
        if not chosen:
            return
        p = Path(chosen)
        dirs = self._photo_dirs()
        if any(d == p for d in dirs):
            app_msg(self.root, "提示", "该文件夹已在列表中", kind="info")
            self._select_photo_dir(p)
            return
        dirs.append(p)
        self._save_photo_dirs(dirs)
        self._refresh_photos()
        self._select_photo_dir(p)
        self._set_status(f"已添加文件夹: {p.name}", "ok")

    def _remove_photo_dir(self) -> None:
        """移除当前选中的自选文件夹(不删除磁盘文件)."""
        sel = self.dir_tree.selection()
        if not sel:
            app_msg(self.root, "提示", "请先点击左侧要移除的文件夹")
            return
        item = sel[0]
        vals = self.dir_tree.item(item, "values")
        if len(vals) < 2:
            return
        if vals[1] == "root":
            root_path = Path(vals[0])
        else:
            parent = self.dir_tree.parent(item)
            if not parent:
                return
            root_path = Path(self.dir_tree.item(parent, "values")[0])
        dirs = [d for d in self._photo_dirs() if d != root_path]
        self._save_photo_dirs(dirs)
        self._current_dir = None
        self._refresh_photos()

    def _select_photo_dir(self, target: Path) -> None:
        for item in self.dir_tree.get_children():
            vals = self.dir_tree.item(item, "values")
            if len(vals) >= 2 and Path(vals[0]) == target:
                self.dir_tree.selection_set(item)
                self._on_dir_selected()
                return
            for sub in self.dir_tree.get_children(item):
                sv = self.dir_tree.item(sub, "values")
                if len(sv) >= 2 and Path(sv[0]) == target:
                    self.dir_tree.selection_set(sub)
                    self._on_dir_selected()
                    return

    def _refresh_photos(self) -> None:
        # 重建目录树:自选文件夹 -> 子文件夹(仅浏览用户选择的目录)
        for item in self.dir_tree.get_children():
            self.dir_tree.delete(item)
        roots = self._photo_dirs()
        for root in roots:
            rid = self.dir_tree.insert("", "end", text=f"▸ {root.name}",
                                       values=(str(root), "root"), open=True)
            if not root.exists():
                continue
            try:
                for sub in sorted(root.iterdir()):
                    if not sub.is_dir() or sub.name.startswith("_"):
                        continue
                    self.dir_tree.insert(rid, "end", text=f"  {sub.name}",
                                         values=(str(sub), "day"))
            except OSError:
                pass
        if roots:
            first = self.dir_tree.get_children()[0]
            self.dir_tree.selection_set(first)
            self._on_dir_selected()
        else:
            self._current_dir = None
            self._photo_files = []
            self.photo_info.config(text="请点击「＋ 选择文件夹」添加要整理的照片目录")
            self._render_thumbs()

    def _on_dir_selected(self, event=None) -> None:
        sel = self.dir_tree.selection()
        if not sel:
            return
        item = sel[0]
        vals = self.dir_tree.item(item, "values")
        if len(vals) < 2:
            return
        path = Path(vals[0])
        kind = vals[1]
        if kind == "root":
            # 点击自选根文件夹:只显示根目录下直接散放的照片
            self._current_dir = path
            files = ([f for f in path.iterdir()
                      if f.is_file() and f.suffix.lower() in IMG_SUFFIXES]
                     if path.exists() else [])
            self._load_photos(sorted(files))
        else:
            self._current_dir = path
            files = ([f for f in path.iterdir()
                      if f.is_file() and f.suffix.lower() in IMG_SUFFIXES]
                     if path.exists() else [])
            self._load_photos(sorted(files))

    def _load_photos(self, files: list[Path]) -> None:
        self._photo_files = list(files)
        self._photo_files_version += 1
        self._thumb_page = 0
        self._thumb_render_key = None
        self._render_thumbs()

    def _goto_thumb_page(self, delta: int) -> None:
        self._thumb_page = max(0, self._thumb_page + delta)
        self._render_thumbs()

    def _prev_thumb_page(self) -> None:
        self._goto_thumb_page(-1)

    def _next_thumb_page(self) -> None:
        self._goto_thumb_page(1)

    def _decode_thumb(self, f: Path, size: tuple[int, int]):
        """后台解码单张缩略图：JPEG draft 降采样 + 有界 LRU，避免全量解码原图。"""
        if not _HAS_PIL:
            return None
        try:
            st = f.stat()
            key = (str(f.resolve()), st.st_mtime_ns, st.st_size, size)
            cached, hit = self._thumb_pil_cache.lookup(key)
            if hit:
                return cached
            with Image.open(f) as raw:
                if hasattr(raw, "draft"):
                    raw.draft("RGB", size)
                img = raw.convert("RGB")
                img.thumbnail(size)
            self._thumb_pil_cache.store(key, img)
            return img
        except Exception:
            return None

    def _load_thumbs_async(self, gen: int, page_files: list[Path],
                           slots: list[tuple[int, int, int]],
                           size: tuple[int, int]) -> None:
        items = []
        for f, (idx, cx, cy) in zip(page_files, slots):
            if gen != self._thumb_gen:
                return
            items.append((idx, cx, cy, self._decode_thumb(f, size)))
        if gen != self._thumb_gen:
            return
        try:
            self.root.after(0, lambda: self._apply_thumbs(gen, items))
        except Exception:
            pass

    def _apply_thumbs(self, gen: int, items: list[tuple]) -> None:
        if gen != self._thumb_gen:
            return
        c = self.photo_canvas
        for idx, cx, cy, img in items:
            if img is None:
                continue
            try:
                photo = ImageTk.PhotoImage(img)
            except Exception:
                continue
            self._thumb_refs.store((gen, idx), photo)
            c.create_image(cx, cy, image=photo)

    def _render_thumbs(self) -> None:
        """仅渲染当前可视页，缩略图在后台线程解码，避免主线程全量解码原图。"""
        c = self.photo_canvas
        cw, ch = c.winfo_width(), c.winfo_height()
        if cw < 40 or ch < 40:
            return
        files = getattr(self, "_photo_files", [])
        cell_w, cell_h = 150, 140
        cols = max(1, (cw - 16) // cell_w)
        rows_per_page = max(1, (ch - 16) // cell_h)
        per_page = cols * rows_per_page
        pages = max(1, (len(files) + per_page - 1) // per_page)
        self._thumb_page = min(getattr(self, "_thumb_page", 0), pages - 1)
        key = (cw, ch, self._thumb_page, len(files), self._photo_files_version)
        if key == self._thumb_render_key:
            return
        self._thumb_render_key = key
        self._thumb_gen += 1
        gen = self._thumb_gen
        self._thumb_refs.clear()
        c.delete("all")
        if not files:
            self.photo_info.config(text="共 0 张照片")
            self.prev_thumb_btn.config(state="disabled")
            self.next_thumb_btn.config(state="disabled")
            msg = ("尚未选择文件夹\n\n点击「＋ 选择文件夹」添加要整理的照片目录\n"
                   "照片整理只访问你自己选择的文件夹" if not self._photo_dirs()
                   else "该目录暂无照片")
            c.create_text(max(120, cw // 2), max(100, ch // 2),
                          text=msg, font=T.F_BODY, fill=T.MUTED, justify="center")
            return
        start = self._thumb_page * per_page
        page_files = files[start:start + per_page]
        self.photo_info.config(
            text=f"共 {len(files)} 张照片 · 第 {self._thumb_page + 1}/{pages} 页")
        self.prev_thumb_btn.config(state="normal" if self._thumb_page > 0 else "disabled")
        self.next_thumb_btn.config(state="normal" if self._thumb_page + 1 < pages else "disabled")
        slots = []
        for i, f in enumerate(page_files):
            row, col = divmod(i, cols)
            x = 8 + col * cell_w
            y = 8 + row * cell_h
            c.create_rectangle(x, y, x + cell_w - 8, y + cell_h - 8,
                               fill=T.CHIP, outline=T.BORDER, width=1)
            cx, cy = x + (cell_w - 8) // 2, y + 52
            c.create_rectangle(x + 20, y + 16, x + cell_w - 28, y + 88,
                               fill="#EEF0F2", outline="")
            slots.append((start + i, cx, cy))
            name = f.name
            if len(name) > 16:
                name = name[:14] + "…"
            c.create_text(cx, y + cell_h - 28, text=name,
                          font=T.F_TINY, fill=T.TEXT)
        threading.Thread(target=self._load_thumbs_async,
                         args=(gen, page_files, slots, (cell_w - 24, cell_h - 48)),
                         daemon=True).start()

    # ------------------------------------------------------------------
    # 照片按日期归档:OCR 识别画面内的业务日期 -> 建日期文件夹 -> 移入/复制对应照片
    # 一张汇总表截图可能跨多个日期,每个日期文件夹各放一份(主日期移动,其余复制)
    # ------------------------------------------------------------------
    _photo_date_cache = _BoundedCache(maxsize=512)
    _photo_cache_lock = threading.Lock()
    _PH_MIN_VOTES = 3        # 主日期最低票数
    _PH_MIN_RATIO = 0.25    # 次要日期至少为主日期票数的 1/4,避免噪声当天
    _PH_MAX_DATES = 3        # 一张图最多归入几个日期文件夹

    # 汇总表截图里的日期写法:12.22 / 12. 22 / 12月22日 / 2026年12月22日 / 20261222
    _PH_DOT = re.compile(r"(?<!\d)(\d{1,2})\s*[.、/\-]\s*(\d{1,2})(?!\d)")
    _PH_CN = re.compile(r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
    _PH_YMD = re.compile(r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)")
    _PH_FILE_YEAR = re.compile(r"(20\d{2})\d{4}")

    @classmethod
    def _vote_photo_dates(cls, texts: list[str], default_year: int) -> list[tuple[date, int]]:
        """从整图 OCR 文本里找日报表格日期,多行投票,可返回多个日期.

        一张截图是一张日报表,每行都有「月.日」;票数不足的一律不采纳,
        避免把重量(25.36)、时间(8:05)之类数字误当成日期。
        返回 [(日期, 票数)],按票数降序,首项是主日期。
        """
        votes: dict[tuple[int, int, int], int] = {}

        def add(y: int, m: int, d: int, w: int = 1) -> None:
            if 1 <= m <= 12 and 1 <= d <= 31 and 2000 <= y <= 2100:
                votes[(y, m, d)] = votes.get((y, m, d), 0) + w

        for t in texts:
            for p in cls._PH_CN.finditer(t):
                add(int(p[1]), int(p[2]), int(p[3]), 2)
            for p in cls._PH_YMD.finditer(t):
                add(int(p[1]), int(p[2]), int(p[3]), 2)
            for p in cls._PH_DOT.finditer(t):
                add(default_year, int(p[1]), int(p[2]))
        if not votes:
            return []
        ranked = sorted(votes.items(), key=lambda kv: (-kv[1], kv[0]))
        top_n = ranked[0][1]
        if top_n < cls._PH_MIN_VOTES:
            return []
        floor = max(cls._PH_MIN_VOTES, top_n * cls._PH_MIN_RATIO)
        out: list[tuple[date, int]] = []
        for (y, m, d), n in ranked[:cls._PH_MAX_DATES]:
            if n < floor:
                continue
            try:
                out.append((date(y, m, d), n))
            except ValueError:
                continue
        return out

    @classmethod
    def _photo_dates_from_content(cls, path: Path) -> list[date]:
        """按画面内容识别日报表格日期:整图 OCR + 多行日期投票,可返回多个日期.

        这些照片是日报汇总表截图,不是单张收料单,不能套用收料单版式的
        「装车日期」(那样只会得到"日期按今天"兜底或编号里的乱值)。
        结果按 路径+修改时间+大小 缓存,避免重复点整理时反复跑 OCR。
        """
        if not _HAS_PIL:
            return []
        try:
            key = file_sha256(path)
        except OSError:
            return []
        if not key:
            return []
        cached, hit = cls._photo_date_cache.lookup(key)
        if hit:
            return cached
        result: list[date] = []
        try:
            from .image_io import imread
            from .ocr import get_engine
            from .preprocess import preprocess_image

            img = imread(path)
            if img is not None:
                base = preprocess_image(img)
                res, _ = get_engine()(base)
                texts = [str(r[1]).strip() for r in (res or [])
                         if str(r[1]).strip()]
                m = cls._PH_FILE_YEAR.search(path.name)
                year = int(m[1]) if m else date.today().year
                result = [d for d, _ in cls._vote_photo_dates(texts, year)]
        except Exception:
            result = []
        cls._photo_date_cache.store(key, result)
        return result

    @classmethod
    def _photo_date_from_content(cls, path: Path) -> date | None:
        """兼容入口:只取画面主日期."""
        dates = cls._photo_dates_from_content(path)
        return dates[0] if dates else None

    def _organize_root(self) -> Path | None:
        """取当前选中的自选根文件夹(选中子目录时自动回到所属根目录)."""
        sel = self.dir_tree.selection()
        if not sel:
            return None
        vals = self.dir_tree.item(sel[0], "values")
        if len(vals) < 2:
            return None
        p = Path(vals[0])
        roots = self._photo_dirs()
        if vals[1] == "root":
            return p
        for r in roots:
            if p == r or r in p.parents:
                return r
        return p.parent if p.parent in roots else None

    def _photo_organize_by_date(self) -> None:
        """按照片画面日期归档:只扫描自选根目录下直接散放的照片,不递归子文件夹."""
        if getattr(self, "_photo_busy", False):
            self._photo_cancel.set()
            self._set_status("正在取消当前任务...", "info")
            return
        if self._is_running():
            app_msg(self.root, "提示", "识别或汇总任务运行中,请等待完成", kind="warning")
            return
        root = self._organize_root()
        if not root or not root.exists():
            app_msg(self.root, "提示", "请先点击「＋ 选择文件夹」选择要整理的根目录")
            return
        try:
            # 只看根目录这一层的图片文件;已归档到日期子文件夹的照片一律不碰
            photos = sorted(f for f in root.iterdir()
                            if f.is_file() and f.suffix.lower() in IMG_SUFFIXES)
        except OSError as e:
            app_msg(self.root, "错误", f"无法读取目录: {e}", kind="error")
            return
        if not photos:
            hint = ("根目录下没有散放照片,无需整理。\n\n"
                    "把新照片直接放进根目录后再点「按日期整理」即可;\n"
                    "已归档到日期子文件夹的照片不会被扫描或改动。")
            app_msg(self.root, "提示", hint)
            return

        self._photo_busy = True
        self._photo_cancel = threading.Event()
        self.photo_organize_btn.set_text("取消整理")
        self.photo_organize_btn.set_style(bg=T.DANGER, fg="#FFFFFF", hover_bg=T.DANGER)
        self._set_status(f"正在识别 0 / {len(photos)} 张照片...", "info")
        threading.Thread(target=self._photo_organize_worker,
                         args=(root, photos), daemon=True).start()

    @staticmethod
    def _free_name(dst: Path) -> Path:
        """目标同名时改用 _1/_2 ... 后缀,不覆盖已有文件."""
        if not dst.exists():
            return dst
        stem, suffix = dst.stem, dst.suffix
        n = 1
        while (dst.parent / f"{stem}_{n}{suffix}").exists():
            n += 1
        return dst.parent / f"{stem}_{n}{suffix}"

    @classmethod
    def _photo_targets(cls, root: Path, f: Path, dates: list[date]) -> list[Path]:
        """按日期生成目标路径:日期文件夹 + 文件名日期段同步改成该文件夹日期.

        首项是票数最高的主日期(移动原件),其余为次要日期(复制副本)。
        """
        return [root / f"{d.year}年{d.month}月{d.day}日" / cls._name_with_date(f.name, d)
                for d in dates]

    def _photo_organize_worker(self, root: Path, photos: list[Path]) -> None:
        cancel = self._photo_cancel
        changed, copies, ok, unknown, failed = [], [], 0, [], []
        total = len(photos)
        for i, f in enumerate(photos, 1):
            if cancel.is_set():
                break
            self.root.after(0, lambda idx=i, name=f.name: self._photo_organize_progress(idx, total, name))
            dates = self._photo_dates_from_content(f)
            if not dates:
                unknown.append(str(f.relative_to(root)))
                continue
            targets = self._photo_targets(root, f, dates)
            # 先复制到次要日期文件夹,再移动主日期,避免源文件已不存在
            for dst in targets[1:]:
                try:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if dst.exists() and same_photo_content(dst, f):
                        continue  # 已有一份相同照片,幂等跳过
                    real = self._free_name(dst)
                    shutil.copy2(str(f), str(real))
                    copies.append(f"{f.relative_to(root)}  ⇒  {real.relative_to(root)}")
                except OSError as e:
                    failed.append(f"{f.relative_to(root)} (副本): {e}")
            main = targets[0]
            if f == main:
                ok += 1
                continue
            try:
                main.parent.mkdir(parents=True, exist_ok=True)
                dst = self._free_name(main)
                shutil.move(str(f), str(dst))
                changed.append(f"{f.relative_to(root)}  →  {dst.relative_to(root)}")
            except OSError as e:
                failed.append(f"{f.relative_to(root)}: {e}")
        self.root.after(0, lambda: self._photo_organize_done(
            root, total, changed, copies, ok, unknown, failed, cancel.is_set()))

    def _photo_organize_progress(self, idx: int, total: int, name: str) -> None:
        self._set_status(f"正在识别 {idx} / {total} 张 · {name}", "info")
        self.photo_info.config(text=f"正在识别 {idx} / {total} 张")

    def _photo_organize_done(self, root: Path, total: int, changed: list[str],
                             copies: list[str], ok: int, unknown: list[str],
                             failed: list[str], cancelled: bool) -> None:
        self._photo_busy = False
        self.photo_organize_btn.set_text("按日期整理")
        self.photo_organize_btn.set_style(bg=T.PRIMARY, fg="#FFFFFF",
                                          hover_bg=RoundedButton._darken(T.PRIMARY))
        title = "照片整理已取消" if cancelled else "照片整理完成"
        lines = [f"根目录: {root}",
                 "日期来源: 画面内日报表格日期(整图 OCR 多行投票,不采信文件名/EXIF)",
                 "一张图含多个日期时,主日期移入原件,其余日期各复制一份(文件名日期同步修正)",
                 f"本次扫描根目录散放照片 {total} 张 | 已整理归位 {len(changed)} 张 | 多日期副本 {len(copies)} 份"
                 f" | 本来就正确 {ok} 张 | 画面日期未识别 {len(unknown)} 张 | 失败 {len(failed)} 张"]
        if cancelled:
            lines.insert(0, "已手动取消,已完成的部分已生效。")
        if changed:
            lines.append("")
            lines.append("【已整理】原位置 → 新位置(相对根目录)")
            lines.extend("  " + item for item in changed[:40])
            if len(changed) > 40:
                lines.append(f"  …其余 {len(changed) - 40} 张")
        if copies:
            lines.append("")
            lines.append("【多日期副本】同一张图 ⇒ 另一个日期文件夹也放一份")
            lines.extend("  " + item for item in copies[:40])
            if len(copies) > 40:
                lines.append(f"  …其余 {len(copies) - 40} 份")
        if unknown:
            lines.append("")
            lines.append("【画面日期未识别,未改动】" + "、".join(unknown[:15])
                         + ("…" if len(unknown) > 15 else ""))
        if failed:
            lines.append("")
            lines.append("【移动失败】" + "\n  ".join(failed[:15]))
        dlg = AppDialog(self.root, title,
                        kind="warning" if (failed or cancelled) else "success", width=660)
        dlg.set_subtitle("按画面内日报日期修正文件名并归入对应日期文件夹(多日期各放一份)")
        dlg.add_scroll_text("\n".join(lines), height=14)
        dlg.add_button("关闭", dlg.close, primary=True, width=88)
        dlg.show()
        self._set_status(f"照片整理{'已取消' if cancelled else '完成'}: 已归位 {len(changed)} 张",
                         "warn" if (failed or cancelled) else "ok")
        self._refresh_photos()

    # ------------------------------------------------------------------
    # 核对日期:检查已归档日期文件夹里的照片与文件夹日期是否对应
    # 「按日期整理」负责根目录散放照片,两者互不干扰
    # ------------------------------------------------------------------
    def _photo_check_dates(self) -> None:
        """检查日期文件夹里的照片:选中某日期文件夹则只核对该文件夹,选根目录则核对全部."""
        if getattr(self, "_photo_busy", False):
            self._photo_cancel.set()
            self._set_status("正在取消当前任务...", "info")
            return
        if self._is_running():
            app_msg(self.root, "提示", "识别或汇总任务运行中,请等待完成", kind="warning")
            return
        root = self._organize_root()
        if not root or not root.exists():
            app_msg(self.root, "提示", "请先点击「＋ 选择文件夹」选择要整理的根目录")
            return
        sel = self.dir_tree.selection()
        vals = self.dir_tree.item(sel[0], "values") if sel else []
        kind = vals[1] if len(vals) >= 2 else "root"
        try:
            if kind == "day":
                cand = [Path(vals[0])]
            else:
                cand = sorted(d for d in root.iterdir()
                              if d.is_dir() and not d.name.startswith("_"))
            day_dirs = [d for d in cand if _parse_dir_date(d.name) is not None]
            photos: list[Path] = []
            for d in day_dirs:
                photos.extend(sorted(f for f in d.iterdir()
                                     if f.is_file() and f.suffix.lower() in IMG_SUFFIXES))
        except OSError as e:
            app_msg(self.root, "错误", f"无法读取目录: {e}", kind="error")
            return
        if not photos:
            app_msg(self.root, "提示",
                    "所选范围内没有已归档照片。\n\n根目录散放的照片请点「按日期整理」。")
            return
        self._photo_busy = True
        self._photo_cancel = threading.Event()
        self.photo_check_btn.set_text("取消核对")
        self.photo_check_btn.set_style(bg=T.DANGER, fg="#FFFFFF",
                                       hover_bg=T.DANGER, outline=T.DANGER)
        self._set_status(f"正在核对 0 / {len(photos)} 张照片...", "info")
        threading.Thread(target=self._photo_check_worker,
                         args=(root, photos, len(day_dirs)), daemon=True).start()

    def _photo_check_worker(self, root: Path, photos: list[Path], dir_count: int) -> None:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        from itertools import islice

        cancel = self._photo_cancel
        total = len(photos)
        # 先预热 OCR 引擎,避免多线程同时首次初始化会话
        try:
            from .ocr import warmup_engines
            warmup_engines()
        except Exception:
            pass
        # 阶段1:并行 OCR(与 main.py 一样共享 get_engine),分批提交以便及时取消
        dates_map: dict[Path, list[date]] = {}
        nw = max(1, min(8, os.cpu_count() or 4))
        try:
            from .ocr import recommended_workers
            nw = recommended_workers()
        except Exception:
            pass
        done = 0
        it = iter(photos)
        with ThreadPoolExecutor(max_workers=nw) as ex:
            batch = list(islice(it, nw * 2))
            while batch and not cancel.is_set():
                futs = {ex.submit(self._photo_dates_from_content, f): f for f in batch}
                for fut in as_completed(futs):
                    f = futs[fut]
                    try:
                        dates_map[f] = fut.result()
                    except Exception:
                        dates_map[f] = []
                    done += 1
                    self.root.after(0, lambda idx=done, name=f.name:
                                    self._photo_check_progress(idx, total, name))
                batch = list(islice(it, nw * 2))
        # 阶段2:串行归位,避免并发移动互相影响
        moved, copies, ok, unknown, failed, skipped = [], [], 0, [], [], []
        for f in photos:
            if cancel.is_set():
                break
            dates = dates_map.get(f, [])
            if not dates:
                unknown.append(str(f.relative_to(root)))
                continue
            cur = _parse_dir_date(f.parent.name)
            if cur in dates:
                ok += 1  # 文件夹日期在画面日期集合内(含一图多日期副本)即视为对应
                continue
            targets = self._photo_targets(root, f, dates)
            # 先补齐次要日期副本,再移动主日期,避免源文件已不存在
            for dst in targets[1:]:
                try:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if dst.exists() and same_photo_content(dst, f):
                        continue
                    real = self._free_name(dst)
                    shutil.copy2(str(f), str(real))
                    copies.append(f"{f.relative_to(root)}  ⇒  {real.relative_to(root)}")
                except OSError as e:
                    failed.append(f"{f.relative_to(root)} (副本): {e}")
            main = targets[0]
            if main.exists() and same_photo_content(main, f):
                skipped.append(f"{f.relative_to(root)}  (目标已有相同文件 {main.relative_to(root)})")
                continue
            try:
                main.parent.mkdir(parents=True, exist_ok=True)
                dst = self._free_name(main)
                shutil.move(str(f), str(dst))
                moved.append(f"{f.relative_to(root)}  →  {dst.relative_to(root)}")
            except OSError as e:
                failed.append(f"{f.relative_to(root)}: {e}")
        self.root.after(0, lambda: self._photo_check_done(
            root, total, dir_count, moved, copies, ok, unknown, failed, skipped,
            cancel.is_set()))

    def _photo_check_progress(self, idx: int, total: int, name: str) -> None:
        self._set_status(f"正在核对 {idx} / {total} 张 · {name}", "info")
        self.photo_info.config(text=f"正在核对 {idx} / {total} 张")

    def _photo_check_done(self, root: Path, total: int, dir_count: int,
                          moved: list[str], copies: list[str], ok: int,
                          unknown: list[str], failed: list[str], skipped: list[str],
                          cancelled: bool) -> None:
        self._photo_busy = False
        self.photo_check_btn.set_text("核对日期")
        self.photo_check_btn.set_style(bg="#EEF2F7", fg=T.TEXT2,
                                       hover_bg="#D9E2EE", outline="#CCD5E0")
        title = "照片核对已取消" if cancelled else "照片核对完成"
        lines = [f"根目录: {root}",
                 f"检查范围: {dir_count} 个日期文件夹里的 {total} 张已归档照片(不含根目录散放照片)",
                 "判定: 文件夹日期在画面 OCR 投票日期集合内即视为对应(兼容一图多日期各放一份)",
                 "不对应时按票数最高的主日期移入原件,其余日期各复制一份(文件名日期同步修正)",
                 f"错放已归位 {len(moved)} 张 | 多日期副本 {len(copies)} 份 | 本来就对应 {ok} 张"
                 f" | 画面日期未识别 {len(unknown)} 张 | 目标已有相同文件 {len(skipped)} 张"
                 f" | 失败 {len(failed)} 张"]
        if cancelled:
            lines.insert(0, "已手动取消,已完成的部分已生效。")
        if moved:
            lines.append("")
            lines.append("【错放已归位】原位置 → 新位置(相对根目录)")
            lines.extend("  " + x for x in moved[:40])
            if len(moved) > 40:
                lines.append(f"  …其余 {len(moved) - 40} 张")
        if copies:
            lines.append("")
            lines.append("【多日期副本】同一张图 ⇒ 另一个日期文件夹也放一份")
            lines.extend("  " + x for x in copies[:40])
            if len(copies) > 40:
                lines.append(f"  …其余 {len(copies) - 40} 份")
        if unknown:
            lines.append("")
            lines.append("【画面日期未识别,未改动】" + "、".join(unknown[:15])
                         + ("…" if len(unknown) > 15 else ""))
        if skipped:
            lines.append("")
            lines.append("【目标已有相同文件,未改动】")
            lines.extend("  " + x for x in skipped[:40])
        if failed:
            lines.append("")
            lines.append("【失败】")
            lines.extend("  " + x for x in failed[:40])
        dlg = AppDialog(self.root, title,
                        kind="warning" if (failed or cancelled) else "success", width=700)
        dlg.set_subtitle("按画面内日报日期核对已归档文件夹,不对应的照片自动归位")
        dlg.add_scroll_text("\n".join(lines), height=14)
        dlg.add_button("关闭", dlg.close, primary=True, width=88)
        dlg.show()
        self._set_status(f"照片核对{'已取消' if cancelled else '完成'}: 已归位 {len(moved)} 张",
                         "warn" if (failed or cancelled) else "ok")
        self._refresh_photos()

    _NAME_DATE_PATTERNS = (
        re.compile(r"(20\d{2})\s*[年\-._/]\s*(\d{1,2})\s*[月\-._/]\s*(\d{1,2})"),
        re.compile(r"(20\d{2})(\d{2})(\d{2})"),
    )

    @classmethod
    def _name_with_date(cls, name: str, d: date) -> str:
        """把文件名里的日期替换为 d,其余字符不变;原本无日期则加日期前缀."""
        for idx, pat in enumerate(cls._NAME_DATE_PATTERNS):
            m = pat.search(name)
            if not m:
                continue
            raw = m.group(0)
            if "年" in raw:
                rep = f"{d.year}年{d.month}月{d.day}日"
            elif idx == 0:
                sep = next((s for s in "-_./" if s in raw), "-")
                rep = f"{d.year:04d}{sep}{d.month:02d}{sep}{d.day:02d}"
            else:
                rep = f"{d.year:04d}{d.month:02d}{d.day:02d}"
            return name[:m.start()] + rep + name[m.end():]
        return f"{d.year:04d}{d.month:02d}{d.day:02d}_{name}"

    # ==============================================================
    # 页面 3:运行日志
    # ==============================================================
    def _build_logs(self) -> None:
        p = tk.Frame(self.content, bg=T.BG)
        self._pages["logs"] = p
        wrap = tk.Frame(p, bg=T.BG)
        wrap.pack(fill="both", expand=True, padx=32, pady=24)
        page_header(wrap, "", "查看识别运行记录与详细日志")

        bar = tk.Frame(wrap, bg=T.BG)
        bar.pack(fill="x", pady=(8, 12))
        self._rbtn(bar, "打开日志目录", self._open_log_dir, "ghost", width=110, height=32).pack(side="left")
        self._rbtn(bar, "清空显示", self._clear_log_view, "ghost", width=88, height=32).pack(side="left", padx=(6, 0))
        self.log_filter = tk.StringVar(value="全部")
        self._filter_btns: dict[str, RoundedButton] = {}
        chip_box = tk.Frame(bar, bg=T.BG)
        chip_box.pack(side="right")
        for val, label, w in [("全部", "全部", 62), ("[RUN]", "[RUN]", 76),
                              ("[IMG]", "[IMG]", 76), ("[OUTPUT]", "[OUTPUT]", 94)]:
            b = RoundedButton(chip_box, label, lambda v=val: self._set_log_filter(v),
                              bg="#EEF2F7", fg=T.TEXT2, hover_bg="#DDE8FE",
                              outline="#DDE2EC", width=w, height=28, radius=14,
                              font=(T.FONT, 9))
            b.pack(side="left", padx=(4, 0))
            self._filter_btns[val] = b
        self._set_log_filter("全部", refresh=False)

        body = tk.Frame(wrap, bg=T.BG)
        body.pack(fill="both", expand=True)

        # 左:运行记录(圆角日期卡片列表)
        list_card = card(body)
        list_card.pack(side="left", fill="both", padx=(0, 12))
        list_card.configure(width=380)
        tk.Label(list_card, text="运行记录", font=(T.FONT, 11, "bold"),
                 fg=T.TEXT, bg=T.CARD).pack(anchor="w", padx=14, pady=(14, 8))
        run_wrap = tk.Frame(list_card, bg=T.CARD)
        run_wrap.pack(fill="both", expand=True, padx=(10, 4), pady=(0, 12))
        self.run_list_canvas = tk.Canvas(run_wrap, bg=T.CARD, highlightthickness=0,
                                         bd=0, cursor="hand2")
        self.run_list_canvas.pack(side="left", fill="both", expand=True)
        run_sb = RoundScrollbar(run_wrap, command=self.run_list_canvas.yview)
        run_sb.pack(side="right", fill="y", padx=(4, 0))
        self.run_list_canvas.config(yscrollcommand=run_sb.set)
        self.run_list_canvas.bind("<Configure>", lambda e: self._render_run_list())
        self.run_list_canvas.bind("<Button-1>", self._on_run_click)
        self.run_list_canvas.bind("<MouseWheel>", self._on_run_wheel)
        self._run_rows: list[dict] = []
        self._selected_run_date: str | None = None

        # 右:日志内容
        log_card = card(body)
        log_card.pack(side="right", fill="both", expand=True)
        h = tk.Frame(log_card, bg=T.CARD)
        h.pack(fill="x", padx=14, pady=(12, 6))
        self.log_title = tk.Label(h, text="日志内容", font=(T.FONT, 11, "bold"), fg=T.TEXT, bg=T.CARD)
        self.log_title.pack(side="left")
        self.log_count = tk.Label(h, text="", font=T.F_TINY, fg=T.MUTED, bg=T.CARD)
        self.log_count.pack(side="right")
        log_body = tk.Frame(log_card, bg=T.CARD)
        log_body.pack(fill="both", expand=True, padx=(14, 8), pady=(0, 14))
        self.log_view = tk.Text(log_body, font=("Consolas", 9), bg="#FBFCFE",
                                fg=T.TEXT2, relief="flat", wrap="none",
                                highlightthickness=1, highlightbackground=T.BORDER)
        self.log_view.pack(side="left", fill="both", expand=True)
        log_sb = RoundScrollbar(log_body, command=self.log_view.yview)
        log_sb.pack(side="right", fill="y", padx=(4, 0))
        self.log_view.config(yscrollcommand=log_sb.set)
        self.log_view.bind("<MouseWheel>",
                           lambda e: self.log_view.yview_scroll(
                               -1 * (e.delta // 120), "units"))
        self.log_view.config(state="disabled")
        self._log_full_text = ""

    def _set_log_filter(self, val: str, refresh: bool = True) -> None:
        """切换日志级别胶囊按钮."""
        self.log_filter.set(val)
        for k, b in getattr(self, "_filter_btns", {}).items():
            active = (k == val)
            b.set_style(bg=T.PRIMARY if active else "#EEF2F7",
                        fg="#FFFFFF" if active else T.TEXT2,
                        hover_bg=T.PRIMARY if active else "#DDE8FE",
                        outline=None if active else "#DDE2EC")
        if refresh:
            if getattr(self, "_selected_run_date", None):
                self._on_run_selected(date_str=self._selected_run_date)
            else:
                self._refresh_log_content()

    def _render_run_list(self) -> None:
        """把运行记录绘成圆角日期卡片(选中态蓝色高亮)."""
        c = self.run_list_canvas
        c.delete("all")
        w = c.winfo_width()
        if w < 60:
            return
        pad, row_h, gap = 10, 56, 8
        card_w = w - pad * 2 - 4
        for i, r in enumerate(self._run_rows):
            y1 = 8 + i * (row_h + gap)
            y2 = y1 + row_h
            sel = (r.get("date", "") == self._selected_run_date)
            round_rect(c, pad, y1, pad + card_w, y2, 12,
                       T.PRIMARY_LT if sel else T.CHIP,
                       T.PRIMARY if sel else T.BORDER, 1)
            if sel:
                c.create_rectangle(pad + 1, y1 + 12, pad + 5, y2 - 12,
                                   fill=T.PRIMARY, outline="")
            c.create_text(pad + 16, y1 + 19, text=r.get("date", "") or "未知日期",
                          anchor="w", font=(T.FONT, 10, "bold"),
                          fill=T.PRIMARY if sel else T.TEXT)
            label, kind = run_outcome(
                r, self._run_exit_codes.get(r.get("date", "")))
            sw = min(104, max(56, len(label) * 10 + 18))
            sx2, sx1 = pad + card_w - 10, pad + card_w - 10 - sw
            badge_bg, badge_fg = OUTCOME_COLORS[kind]
            round_rect(c, sx1, y1 + 9, sx2, y1 + 29, 10, badge_bg, None)
            c.create_text((sx1 + sx2) // 2, y1 + 19, text=label,
                          font=T.F_TINY, fill=badge_fg)
            try:
                ok_n = int(r.get("ok") or 0)
                fail_n = int(r.get("fail") or 0)
                yellow_n = int(r.get("yellow") or 0)
            except ValueError:
                ok_n = fail_n = yellow_n = 0
            info = f"成功 {ok_n} · 失败 {fail_n}"
            if yellow_n:
                info += f" · 标黄 {yellow_n}"
            c.create_text(pad + 16, y1 + 40, text=info, anchor="w",
                          font=T.F_TINY, fill=T.MUTED)
        total = 16 + len(self._run_rows) * (row_h + gap)
        c.config(scrollregion=(0, 0, w, max(total, c.winfo_height())))

    def _on_run_wheel(self, event) -> None:
        c = self.run_list_canvas
        sr = c.cget("scrollregion")
        total = float(sr.split()[3]) if sr else float(max(1, c.winfo_height()))
        first = c.yview()[0]
        c.yview_moveto(max(0.0, min(1.0, first - event.delta / max(1.0, total))))

    def _on_run_click(self, event) -> None:
        c = self.run_list_canvas
        sr = c.cget("scrollregion")
        offset = float(sr.split()[3]) * c.yview()[0] if sr else 0.0
        y = event.y + offset - 8
        row_h, gap = 56, 8
        idx = int(y // (row_h + gap))
        if 0 <= idx < len(self._run_rows) and y % (row_h + gap) <= row_h:
            self._on_run_selected(date_str=self._run_rows[idx].get("date", ""))

    def _refresh_logs(self) -> None:
        runs = self._all_runs()
        # 运行记录只展示最近 7 个日期,每个日期保留最新一次,避免几个月的历史日志刷屏
        seen = set()
        rows = []
        for r in runs:
            date_key = r.get("date", "")
            if date_key in seen:
                continue
            seen.add(date_key)
            rows.append(r)
            if len(rows) >= 7:
                break
        self._run_rows = rows
        if rows:
            self._selected_run_date = rows[0].get("date", "")
            self._on_run_selected(date_str=self._selected_run_date)
        else:
            self._selected_run_date = None
            self._log_full_text = "(暂无日志记录)"
            self._refresh_log_content()
            self.log_title.config(text="日志内容")
            self._render_run_list()

    def _load_run_log(self, date_str: str) -> list[str]:
        """只取指定日期最后一次运行的日志(明细行 + 收尾 [RUN]),不串入其他运行或历史文件.

        单次运行在日志文件中的结构是先若干明细行、最后一条 [RUN] 汇总行,
        因此按 [RUN] 切块,只保留 [RUN] 中 date=date_str 的那一块。
        """
        files = self._log_files()
        key = (date_str, log_files_signature(files))
        cached, hit = self._run_log_cache.lookup(key)
        if hit:
            return list(cached)
        result: list[str] = []
        for f in files:
            try:
                lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            buf: list[str] = []
            matched: list[str] | None = None
            for line in lines:
                buf.append(line)
                if "[RUN]" in line:
                    if f"date={date_str}" in line:
                        matched = buf
                    buf = []
            if matched is not None:
                result = matched
                break
        self._run_log_cache.store(key, result)
        return list(result)

    def _refresh_log_content(self) -> None:
        filt = self.log_filter.get()
        lines = self._log_full_text.splitlines()
        if filt != "全部":
            lines = [ln for ln in lines if filt in ln]
        text = "\n".join(lines)
        self.log_count.config(text=f"{len(lines)} 行")
        self.log_view.config(state="normal")
        self.log_view.delete("1.0", "end")
        self.log_view.insert("1.0", text)
        self.log_view.config(state="disabled")

    def _on_run_selected(self, event=None, date_str=None) -> None:
        if date_str is None:
            date_str = getattr(self, "_selected_run_date", None)
        if not date_str:
            return
        self._selected_run_date = date_str
        self._render_run_list()
        keep = self._load_run_log(date_str)
        filt = self.log_filter.get()
        if filt != "全部":
            keep = [ln for ln in keep if filt in ln]
        self._log_full_text = "\n".join(keep)
        self.log_view.config(state="normal")
        self.log_view.delete("1.0", "end")
        self.log_view.insert("1.0", "\n".join(keep) if keep else "(该日期无详细日志)")
        self.log_view.config(state="disabled")
        self.log_count.config(text=f"{len(keep)} 行")
        self.log_title.config(text=f"日志内容 · {date_str}")

    def _clear_log_view(self) -> None:
        self.log_view.config(state="normal")
        self.log_view.delete("1.0", "end")
        self.log_view.config(state="disabled")

    # ==============================================================
    # 页面 4:配置
    # ==============================================================
    def _build_settings(self) -> None:
        p = tk.Frame(self.content, bg=T.BG)
        self._pages["settings"] = p
        wrap = tk.Frame(p, bg=T.BG)
        wrap.pack(fill="both", expand=True, padx=32, pady=24)
        page_header(wrap, "", "数据源车间、定时任务与识别参数")

        outer = tk.Frame(wrap, bg=T.BG)
        outer.pack(fill="both", expand=True, pady=(8, 0))

        # 左列:数据源 + 识别参数
        left = tk.Frame(outer, bg=T.BG)
        left.pack(side="left", fill="both", expand=True, padx=(0, 12))
        src_card = card(left)
        src_card.pack(fill="both", expand=True, pady=(0, 12))
        card_head(src_card, "folder", T.PRIMARY_LT, T.PRIMARY,
                  "数据源车间", "每个根目录下按日期子目录存放照片")
        lr = tk.Frame(src_card, bg=T.CARD)
        lr.pack(fill="both", expand=True, padx=16)
        self.input_list = RoundListbox(lr, height=8)
        self.input_list.pack(fill="both", expand=True)
        sbtns = tk.Frame(src_card, bg=T.CARD)
        sbtns.pack(fill="x", padx=16, pady=12)
        self._rbtn(sbtns, "＋ 添加", self._add_input_root, "ghost", width=88, height=32).pack(side="left", padx=(0, 6))
        self._rbtn(sbtns, "－ 删除", self._remove_input_root, "ghost", width=88, height=32).pack(side="left", padx=(0, 6))
        self.save_btn = self._rbtn(sbtns, "保存配置", self._save_config, "primary", width=100, height=32)
        self.save_btn.pack(side="left")

        ocr_card = card(left)
        ocr_card.pack(fill="x")
        card_head(ocr_card, "settings", T.WARN_LT, T.WARN, "识别参数")
        orow = tk.Frame(ocr_card, bg=T.CARD)
        orow.pack(fill="x", padx=16, pady=(0, 6))
        tk.Label(orow, text="置信度阈值:", font=(T.FONT, 10), fg=T.TEXT2, bg=T.CARD).pack(side="left")
        self.conf_entry = RoundEntry(orow, width=7)
        self.conf_entry.pack(side="left", padx=(8, 0))
        tk.Label(orow, text="并行线程:", font=(T.FONT, 10), fg=T.TEXT2, bg=T.CARD).pack(side="left", padx=(20, 0))
        self.workers_entry = RoundEntry(orow, width=5)
        self.workers_entry.pack(side="left", padx=(8, 0))
        tk.Label(ocr_card, text="阈值越高越严格;线程数按 CPU 核数调整(默认 8)",
                 font=(T.FONT, 9), fg=T.MUTED, bg=T.CARD).pack(anchor="w", padx=16, pady=(8, 14))

        # 右列:定时任务 + 工具
        right = tk.Frame(outer, bg=T.BG)
        right.pack(side="right", fill="y")
        rc = card(right)
        rc.pack(fill="x")
        rc.configure(width=340)
        card_head(rc, "clock", T.SUCCESS_LT, T.SUCCESS, "定时任务")
        trow = tk.Frame(rc, bg=T.CARD)
        trow.pack(fill="x", padx=16)
        self.task_enabled = tk.BooleanVar(value=False)
        RoundToggle(trow, "启用每日自动运行", variable=self.task_enabled).pack(side="left")
        trow2 = tk.Frame(rc, bg=T.CARD)
        trow2.pack(fill="x", padx=16, pady=(12, 0))
        tk.Label(trow2, text="执行时间", font=(T.FONT, 10), fg=T.TEXT2, bg=T.CARD).pack(side="left")
        self.task_hour = RoundCombo(trow2, values=[f"{h:02d}" for h in range(24)], width=54)
        self.task_hour.pack(side="left", padx=(10, 2))
        tk.Label(trow2, text=":", font=(T.FONT, 11, "bold"), fg=T.TEXT, bg=T.CARD).pack(side="left")
        self.task_minute = RoundCombo(trow2, values=[f"{m:02d}" for m in range(0, 60, 5)], width=54)
        self.task_minute.pack(side="left", padx=(2, 0))
        self._rbtn(trow2, "应用", self._apply_task, "primary", width=68, height=30).pack(side="left", padx=(12, 0))
        self.task_status_lbl = RoundBadge(rc, text="未启用", bg="#E8EAED", fg=T.TEXT2)
        self.task_status_lbl.pack(anchor="w", padx=16, pady=(12, 4))
        tk.Label(rc, text="将创建 Windows 计划任务,每日自动运行日报识别。",
                 font=T.F_TINY, fg=T.MUTED, bg=T.CARD, wraplength=300,
                 justify="left").pack(anchor="w", padx=16, pady=(0, 16))

        tool_card = card(right)
        tool_card.pack(fill="x", pady=(12, 0))
        card_head(tool_card, "help", T.PRIMARY_LT, T.PRIMARY, "工具")
        self.auto_open_var = tk.BooleanVar(
            value=self.cp.getboolean("gui", "auto_open_excel", fallback=True))
        RoundToggle(tool_card, "识别完成后自动打开表格",
                    variable=self.auto_open_var, width=248, height=30).pack(
                        anchor="w", padx=16, pady=(0, 10))
        self.auto_open_var.trace_add("write", lambda *_: self._save_auto_open())
        self._rbtn(tool_card, "打开日志目录", self._open_log_dir, "ghost", width=140, height=32).pack(padx=16, pady=(0, 6))
        self._rbtn(tool_card, "打开车间目录", self._open_output_dir, "ghost", width=140, height=32).pack(padx=16, pady=(0, 6))
        self._rbtn(tool_card, "使用说明", self._open_help, "ghost", width=140, height=32).pack(padx=16, pady=(0, 6))
        self._rbtn(tool_card, "命令行帮助", self._show_cli_help, "ghost", width=140, height=32).pack(padx=16, pady=(0, 14))

        hour, minute = DEFAULT_TASK_TIME.split(":")
        self.task_hour.set(hour)
        self.task_minute.set(minute)

    def _refresh_settings(self) -> None:
        self.input_list.delete(0, "end")
        for r in self._input_roots():
            try:
                rel = r.resolve().relative_to(base_dir().resolve())
                disp = f"./{rel.as_posix()}"
            except ValueError:
                disp = str(r)
            self.input_list.insert("end", disp)
        try:
            self.conf_entry.delete(0, "end")
            self.conf_entry.insert(0, self.cp["ocr"].get("confidence_threshold", "0.85"))
            self.workers_entry.delete(0, "end")
            self.workers_entry.insert(0, self.cp["ocr"].get("workers", "8"))
        except (KeyError, configparser.Error):
            pass
        exists = self._task_exists()
        self.task_enabled.set(exists)
        if exists:
            self.task_status_lbl.config(text="已启用", bg=T.SUCCESS_LT, fg=T.SUCCESS)
        else:
            self.task_status_lbl.config(text="未启用", bg="#E8EAED", fg=T.TEXT2)
        if hasattr(self, "auto_open_var"):
            self.auto_open_var.set(
                self.cp.getboolean("gui", "auto_open_excel", fallback=True))

    def _save_auto_open(self) -> None:
        """自动打开表格开关即时生效并原子写入 config.ini,无需再点保存配置."""
        try:
            if not self.cp.has_section("gui"):
                self.cp.add_section("gui")
            self.cp["gui"]["auto_open_excel"] = (
                "true" if self.auto_open_var.get() else "false")
            atomic_write_text(self.cfg_path, config_text(self.cp))
        except (OSError, configparser.Error, ValueError):
            pass

    def _to_config_path(self, abs_path: str) -> str:
        try:
            p = Path(abs_path).resolve()
            rel = p.relative_to(base_dir().resolve())
            return f"./{rel.as_posix()}"
        except ValueError:
            return abs_path

    def _add_input_root(self) -> None:
        d = filedialog.askdirectory(title="选择数据源根目录")
        if d:
            self.input_list.insert("end", self._to_config_path(d))

    def _remove_input_root(self) -> None:
        idx = self.input_list.curselection()
        if idx:
            self.input_list.delete(idx)

    def _save_config(self) -> None:
        roots = [self.input_list.get(i) for i in range(self.input_list.size())]
        try:
            conf, workers = validate_ocr_params(
                self.conf_entry.get().strip() or "0.85",
                self.workers_entry.get().strip() or "8")
        except ValueError as e:
            self._set_status("配置参数无效", "error")
            app_msg(self.root, "参数错误", str(e), kind="warning")
            return
        if not self.cp.has_section("paths"):
            self.cp.add_section("paths")
        if not self.cp.has_section("ocr"):
            self.cp.add_section("ocr")
        self.cp["paths"]["input_roots"] = ", ".join(roots)
        self.cp["ocr"]["confidence_threshold"] = str(conf)
        self.cp["ocr"]["workers"] = str(workers)
        try:
            atomic_write_text(self.cfg_path, config_text(self.cp))
        except (OSError, ValueError) as e:
            self._set_status("配置保存失败", "error")
            app_msg(self.root, "错误", f"保存配置失败: {e}", kind="error")
            return
        self._set_status("配置已保存", "ok")
        app_msg(self.root, "完成", "配置已保存", kind="success")
    # ---------------- 定时任务 ----------------
    def _task_exists(self) -> bool:
        now = time.monotonic()
        if now - self._task_cache[0] < 30:
            return self._task_cache[1]
        if self._task_querying.is_set():
            return self._task_cache[1]
        self._task_querying.set()
        try:
            result = subprocess.run(
                ["schtasks", "/query", "/tn", DEFAULT_TASK_NAME, "/fo", "list"],
                capture_output=True, text=True, encoding="gbk", check=False)
            exists = result.returncode == 0 and DEFAULT_TASK_NAME in result.stdout
            self._task_cache = (time.monotonic(), exists)
            return exists
        except Exception:
            return False
        finally:
            self._task_querying.clear()

    def _prefetch_task_status(self) -> None:
        self._task_exists()
        self.root.after(0, lambda: self._refresh_task_status())

    def _refresh_task_status(self) -> None:
        exists = self._task_exists()
        self.task_enabled.set(exists)
        if exists:
            self.task_status_lbl.config(text="已启用", bg=T.SUCCESS_LT, fg=T.SUCCESS)
        else:
            self.task_status_lbl.config(text="未启用", bg="#E8EAED", fg=T.TEXT2)

    def _apply_task(self) -> None:
        exe_path = self._get_exe_path()
        action = "创建" if self.task_enabled.get() else "删除"
        try:
            if action == "创建":
                # 只允许应用目录内的本机可执行文件，防止计划任务指向任意程序
                exe = validate_task_exe(exe_path, base_dir())
                time_str = f"{self.task_hour.get()}:{self.task_minute.get()}"
                if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", time_str):
                    raise ValueError(f"执行时间格式无效: {time_str}")
                # /f 会静默覆盖已有任务，覆盖前先向用户确认
                if self._task_exists() and not messagebox.askyesno(
                        "确认覆盖", "每日计划任务已存在，是否用当前程序路径覆盖？",
                        parent=self.root):
                    self._set_status("已取消覆盖计划任务", "idle")
                    self._refresh_task_status()
                    return
                cmd = ["schtasks", "/create", "/tn", DEFAULT_TASK_NAME,
                       "/tr", schtasks_tr(exe, ("--auto",)),
                       "/sc", "daily", "/st", time_str, "/f"]
            else:
                cmd = ["schtasks", "/delete", "/tn", DEFAULT_TASK_NAME, "/f"]
        except ValueError as e:
            self._set_status(f"定时任务{action}失败", "error")
            app_msg(self.root, "错误", str(e), kind="error")
            self._refresh_task_status()
            return
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, encoding="gbk", check=False)
            if result.returncode == 0:
                self._set_status(f"定时任务{action}成功", "ok")
                self._task_cache = (0.0, False)
                self._refresh_task_status()
                app_msg(self.root, "完成", f"定时任务{action}成功", kind="success")
            else:
                err = result.stderr.strip() or result.stdout.strip()
                self._set_status(f"定时任务{action}失败", "error")
                app_msg(self.root, "错误", f"定时任务{action}失败:\n{err}", kind="error")
        except Exception as e:
            self._set_status(f"定时任务{action}失败", "error")
            app_msg(self.root, "错误", str(e), kind="error")
    def _get_exe_path(self) -> str:
        if getattr(sys, "frozen", False):
            return str(Path(sys.executable).resolve())
        exe = base_dir() / "dist" / "ly-oa.exe"
        if exe.exists():
            return str(exe.resolve())
        return str((base_dir() / "run.py").resolve())

    # ---------------- 工具入口 ----------------
    def _open_help(self) -> None:
        hp = base_dir() / "使用说明.txt"
        if not hp.exists():
            app_msg(self.root, "提示", f"未找到 {hp}", kind="warning")
            return
        try:
            os.startfile(str(hp))
        except Exception as e:
            app_msg(self.root, "错误", str(e), kind="error")
    def _show_cli_help(self) -> None:
        text = ("ly-OA 命令行参数\n\n"
                "ly-oa.exe              无参数打开本界面\n"
                "ly-oa.exe --day YYYY-MM-DD   跑指定日期\n"
                "ly-oa.exe --auto        跑昨天(定时任务用)\n"
                "ly-oa.exe --input <目录> [--date YYYY-MM-DD]  单目录调试\n"
                "ly-oa.exe --gui         强制打开界面\n")
        app_msg(self.root, "帮助", text)
    def _open_log_dir(self) -> None:
        raw = self.cp["paths"].get("log_dir", "./logs")
        p = Path(raw)
        d = p if p.is_absolute() else base_dir() / p
        d.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(d))
        except Exception as e:
            app_msg(self.root, "错误", str(e), kind="error")
    def _open_output_dir(self) -> None:
        roots = self._input_roots()
        if not roots:
            app_msg(self.root, "提示", "未配置数据源根目录", kind="warning")
            return
        p = roots[0].resolve()
        if not p.exists():
            app_msg(self.root, "提示", f"目录不存在: {p}", kind="warning")
            return
        try:
            os.startfile(str(p))
        except Exception as e:
            app_msg(self.root, "错误", str(e), kind="error")
    # ---------------- 运行控制 ----------------
    def _begin_busy(self) -> bool:
        """原子占用运行槽位，保证识别与汇总不会并发写同一状态/日报。"""
        with self._running_lock:
            if self._running_busy:
                return False
            if self._running_proc is not None and self._running_proc.poll() is None:
                return False
            self._running_busy = True
            return True

    def _end_busy(self) -> None:
        with self._running_lock:
            self._running_busy = False

    def _is_running(self) -> bool:
        with self._running_lock:
            if self._running_busy:
                return True
            return self._running_proc is not None and self._running_proc.poll() is None

    def _run_guarded(self, command) -> None:
        if self._is_running():
            app_msg(self.root, "提示", "已有任务正在运行,请等待完成", kind="warning")
            return
        command()

    def _set_running(self, running: bool) -> None:
        state = "disabled" if running else "normal"
        buttons = [getattr(self, "tb_run_btn", None), getattr(self, "save_btn", None),
                   *getattr(self, "run_btns", [])]
        for b in buttons:
            if b is not None:
                try:
                    b.config(state=state)
                except Exception:
                    pass

    def _run_yesterday(self) -> None:
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        self._run_for_date(yesterday)

    def _run_selected_day(self) -> None:
        d = AppDialog(self.root, "跑指定日期", kind="info", width=420)
        d.set_subtitle("手动补跑某一天的收料单识别")
        entry = d.add_entry("日期:", (date.today() - timedelta(days=1)).isoformat(), width=18)
        d.add_note("将扫描所有数据源车间中该日期的文件夹")

        def go():
            ds = entry.get().strip()
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", ds):
                app_msg(d, "提示", "日期格式应为 YYYY-MM-DD", kind="warning")
                return
            d.close()
            self._run_for_date(ds)

        d.add_button("取消", lambda: d.close())
        d.add_button("开始识别", go, primary=True, width=100)
        d.show()

    def _run_for_date(self, date_str: str, input_override: Path | None = None) -> None:
        if not self._begin_busy():
            app_msg(self.root, "提示", "已有任务正在运行,请等待完成", kind="warning")
            return
        self._save_config_quiet()

        exe_path = self._get_exe_path()
        extra = []
        if input_override is not None:
            extra = ["--input", str(input_override)]
        if getattr(sys, "frozen", False):
            cmd = [exe_path, "--day", date_str, "--no-notify"] + extra
        else:
            if exe_path.endswith("run.py"):
                cmd = [sys.executable, "-m", "src.main", "--day", date_str, "--no-notify"] + extra
            else:
                cmd = [exe_path, "--day", date_str, "--no-notify"] + extra

        # 记录运行前的日志字节偏移,完成后只读本次新增内容,避免打开历史表格
        try:
            cfg_now = Config.load()
            log_now = cfg_now.log_dir / f"ly-oa_{date_str.replace('-', '')}.log"
            self._run_log_offset[date_str] = (
                log_now.stat().st_size if log_now.exists() else 0)
        except Exception:
            self._run_log_offset.pop(date_str, None)

        self._set_status(f"正在识别 {date_str}…", "running")
        self._set_running(True)

        def reader():
            rc = -1
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        text=True, encoding="utf-8", errors="replace")
                with self._running_lock:
                    self._running_proc = proc
                for line in proc.stdout:
                    pass
                proc.wait()
                rc = proc.returncode
            except Exception:
                rc = -1
            finally:
                self.root.after(0, lambda code=rc: self._finish_run(date_str, code))

        threading.Thread(target=reader, daemon=True).start()

    def _save_config_quiet(self) -> None:
        """运行前静默原子保存当前配置(不弹提示)."""
        try:
            roots = [self.input_list.get(i) for i in range(self.input_list.size())]
            if roots and self.cp.has_section("paths"):
                self.cp["paths"]["input_roots"] = ", ".join(roots)
            atomic_write_text(self.cfg_path, config_text(self.cp))
        except Exception:
            pass

    def _generate_summary(self) -> None:
        try:
            cfg = Config.load()
        except Exception as e:
            app_msg(self.root, "错误", f"读取配置失败: {e}", kind="error")
            return
        roots = list(cfg.input_roots)
        if not roots:
            app_msg(self.root, "提示", "未配置数据源根目录", kind="warning")
            return
        params = self._ask_summary_params(roots)
        if params is None:
            return
        start, end, out_ws, in_ws = params

        from .summarize import summary_filename
        out_dir = roots[0].parent
        out_path = out_dir / summary_filename(start, end)
        tpl_dir = base_dir() / "参考模板"
        tpl = None
        if tpl_dir.exists():
            cands = [f for f in sorted(tpl_dir.iterdir())
                     if not f.name.startswith("~$") and f.suffix == ".xlsx"
                     and "统计" in f.name and "日统计表" not in f.name]
            if cands:
                tpl = cands[0]
        if tpl is None:
            app_msg(self.root, "提示", f"未找到统计汇总模板,请放到 {tpl_dir}", kind="warning")
            return

        if not self._begin_busy():
            app_msg(self.root, "提示", "已有任务正在运行,请等待完成", kind="warning")
            return
        self._set_status("正在生成汇总表…", "running")
        self._set_running(True)

        def worker():
            try:
                from .summarize import summarize_roots
                n, p = summarize_roots(roots, start, end, out_ws, in_ws, tpl, out_path)
                self.root.after(0, lambda: self._summary_done(n, p, None))
            except Exception as e:
                self.root.after(0, lambda: self._summary_done(0, out_path, e))

        threading.Thread(target=worker, daemon=True).start()

    def _ask_summary_params(self, roots: list[Path]):
        names = [r.name for r in roots]
        out_default = names[0] if names else ""
        in_default = names[1] if len(names) > 1 else out_default
        d = AppDialog(self.root, "生成汇总表", kind="info", width=440)
        d.set_subtitle("按时间段统计车数与净重")
        tk.Label(d.body, text="统计时间段", font=(T.FONT, 10, "bold"),
                 fg=T.TEXT, bg=T.CARD, anchor="w").pack(fill="x", pady=(0, 2))
        se = d.add_entry("开始日期:", date.today().replace(day=1).isoformat(), width=16)
        ee = d.add_entry("结束日期:", date.today().isoformat(), width=16)
        tk.Label(d.body, text="车间对应", font=(T.FONT, 10, "bold"),
                 fg=T.TEXT, bg=T.CARD, anchor="w").pack(fill="x", pady=(10, 2))
        ob = d.add_combo("发出车间:", names, out_default, width=15)
        ib = d.add_combo("收到车间:", names, in_default, width=15)

        def ok():
            try:
                s = datetime.strptime(se.get().strip(), "%Y-%m-%d").date()
                e = datetime.strptime(ee.get().strip(), "%Y-%m-%d").date()
            except ValueError:
                app_msg(d, "提示", "日期格式应为 YYYY-MM-DD", kind="warning")
                return
            if e < s:
                app_msg(d, "提示", "结束日期不能早于开始日期", kind="warning")
                return
            d.close((s, e, ob.get(), ib.get()))

        d.add_button("取消", lambda: d.close())
        d.add_button("生成", ok, primary=True, width=88)
        return d.show()

    def _summary_done(self, n: int, out_path: Path, err) -> None:
        self._end_busy()
        self._set_running(False)
        if err is not None:
            self._set_status(f"汇总失败: {err}", "error")
            app_msg(self.root, "错误", f"生成汇总表失败:\n{err}", kind="error")
            return
        self._set_status(f"汇总完成: {n} 份日报", "ok")
        app_msg(self.root, "汇总完成", f"已汇总 {n} 份日报\n输出: {out_path}", kind="success")
        try:
            os.startfile(str(out_path))
        except Exception:
            pass
        self._refresh_dashboard()

    def _finish_run(self, date_str: str, exit_code=None) -> None:
        with self._running_lock:
            self._running_proc = None
            self._running_busy = False
        self._set_running(False)
        if exit_code is not None:
            self._run_exit_codes[date_str] = exit_code

        offset = self._run_log_offset.pop(date_str, None)
        summary = ""
        rec = {"date": date_str, "status": ""}
        output_files = []
        cfg = None
        try:
            cfg = Config.load()
        except Exception as e:
            summary = f"无法读取配置: {e}"
        if cfg is not None:
            try:
                log_path = cfg.log_dir / f"ly-oa_{date_str.replace('-', '')}.log"
                if log_path.exists():
                    lines = read_run_log_lines(log_path, offset)
                    for line in reversed(lines):
                        if "总计:" in line:
                            summary = line.strip()
                            break
                    if not summary and lines:
                        summary = lines[-1].strip()
                    for line in reversed(lines):
                        if "[RUN]" in line and f"date={date_str}" in line:
                            for key in ("status", "ok", "fail", "yellow"):
                                m = re.search(rf"\b{key}=(\S+)", line)
                                if m:
                                    rec[key] = m.group(1)
                            break
                    for line in lines:
                        if "[OUTPUT]" in line:
                            p = line.split("[OUTPUT]", 1)[-1].strip()
                            if p:
                                output_files.append(p)
                    output_files = list(dict.fromkeys(output_files))
            except Exception as e:
                summary = f"无法读取日志汇总: {e}"

            # 日志是数据而非可执行入口:只允许自动打开数据源目录内的 .xlsx
            allowed = self._input_roots()
            safe_outputs = []
            for p in output_files:
                try:
                    safe_outputs.append(str(validate_output_path(p, allowed)))
                except ValueError:
                    continue
            output_files = safe_outputs

        label, kind = run_outcome(rec, self._run_exit_codes.get(date_str))
        msg_kind = {"ok": "success", "warn": "warning",
                    "idle": "warning", "error": "error"}[kind]
        title = {"ok": "运行完成", "warn": "运行有异常",
                 "idle": "无输入", "error": "执行失败"}[kind]
        self._set_status(f"{date_str} {label}", "warn" if kind == "idle" else kind)
        app_msg(self.root, title,
                f"日期: {date_str}\n结果: {label}\n{summary or '运行已结束,请查看日志。'}",
                kind=msg_kind)
        if kind == "ok":
            notify("ly-OA 识别完成", f"{date_str}\n{summary}", duration="long")
        elif kind == "error":
            notify("ly-OA 执行失败", f"{date_str}\n{summary or '请查看运行日志'}", duration="long")
        opened = 0
        if cfg is not None and cfg.auto_open_excel:
            for p in output_files:
                try:
                    if Path(p).exists():
                        os.startfile(p)
                        opened += 1
                except Exception:
                    pass
            if opened:
                self._set_status(f"已打开 {opened} 个生成的表格", "ok")
        self._refresh_dashboard()
        if getattr(self, "_run_rows", None):
            self._render_run_list()


def main() -> None:
    root = tk.Tk()
    ConfigApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
