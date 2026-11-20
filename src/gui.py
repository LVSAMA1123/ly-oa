"""极简配置 GUI:双击 exe 打开,配置数据源根目录、定时任务与手动执行.

日报默认输出到各数据源目录(车间/日期)下;centralized 日报_dir 在配置中保留但不在 UI 暴露."""
from __future__ import annotations

import configparser
import os
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from datetime import date, datetime, timedelta
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from .config import Config, base_dir
from .notify import notify

DEFAULT_TASK_NAME = "收料单日报"
DEFAULT_TASK_TIME = "08:30"


class RoundedButton(tk.Canvas):
    """自绘圆角按钮:支持 command、禁用(state)、hover 高亮."""

    def __init__(self, parent, text="", command=None, *, bg="#4a90d9", fg="white",
                 hover_bg=None, outline=None, width=110, height=34, radius=14,
                 font=("Microsoft YaHei", 9, "bold")):
        parent_bg = parent.cget("bg") or "#f5f6f8"
        super().__init__(parent, width=width, height=height, bg=parent_bg,
                         highlightthickness=0, bd=0, cursor="hand2")
        self._text = text
        self._command = command
        self._bg = bg
        self._fg = fg
        self._hover_bg = hover_bg or self._darken(bg)
        self._outline = outline
        self._bw = width
        self._bh = height
        self._radius = radius
        self._font = font
        self._disabled = False
        self._draw()
        self.bind("<Button-1>", self._on_click)
        self.bind("<Enter>", lambda e: self._draw(self._hover_bg) if not self._disabled else None)
        self.bind("<Leave>", lambda e: self._draw(self._bg) if not self._disabled else None)

    @staticmethod
    def _darken(hex_color, factor=0.82):
        c = hex_color.lstrip("#")
        try:
            r = int(int(c[0:2], 16) * factor)
            g = int(int(c[2:4], 16) * factor)
            b = int(int(c[4:6], 16) * factor)
        except (ValueError, IndexError):
            return hex_color
        return f"#{r:02x}{g:02x}{b:02x}"

    def _draw(self, fill=None):
        self.delete("all")
        if self._disabled:
            fill = "#dfe4ea"
            fg = "#a0a0a0"
        else:
            fill = fill or self._bg
            fg = self._fg
        x1, y1, x2, y2 = 1, 1, self._bw - 1, self._bh - 1
        r = min(self._radius, (self._bh - 2) // 2)
        pts = (x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
               x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
               x1, y2, x1, y2 - r, x1, y1 + r, x1, y1)
        self.create_polygon(pts, smooth=True, fill=fill, outline=self._outline or fill)
        self.create_text((x1 + x2) // 2, (y1 + y2) // 2, text=self._text,
                         font=self._font, fill=fg)

    def _on_click(self, e):
        if not self._disabled and self._command:
            self._command()

    def config(self, **kw):
        if "state" in kw:
            self._disabled = (kw.pop("state") == "disabled")
            self._draw()
        if kw:
            tk.Canvas.config(self, **kw)


class ConfigApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("ly-OA 收料单日报工具")
        self.root.geometry("860x480")
        self.root.minsize(700, 440)
        self.root.resizable(True, True)

        self.cfg_path = base_dir() / "config.ini"
        self.cp = configparser.ConfigParser()
        self._load_config()

        # 手动运行相关的状态
        self._running_proc: subprocess.Popen | None = None
        self._running_lock = threading.Lock()

        # 缓存:定时任务状态(30 秒),避免每次点选项卡都起子进程
        self._task_cache: tuple[float, bool] = (0.0, False)
        self._task_querying = threading.Event()

        # 按钮引用(供 _set_running 统一禁用/恢复)
        self.run_yesterday_btn = None
        self.run_day_btn = None
        self.summary_btn = None
        self.save_btn = None

        self._build_ui()
        self._refresh_inputs()
        self._set_status("就绪", "idle")

    def _load_config(self) -> None:
        if self.cfg_path.exists():
            self.cp.read(self.cfg_path, encoding="utf-8")
        else:
            self._create_default_config()

    def _create_default_config(self) -> None:
        self.cp["paths"] = {
            "reference_xlsx": "./参考模板/固废填埋日统计表0809.xlsx",
            "template": "./template.json",
            "log_dir": "./logs",
            "input_roots": "./示例车间A, ./示例车间B",
        }
        self.cp["ocr"] = {"confidence_threshold": "0.85"}
        self.cp["driver"] = {"default_driver_name": ""}

    # ---------------- 仪表盘配色 ----------------
    C_BG = "#f5f6f8"            # 内容区底色
    C_CARD = "#ffffff"          # 卡片底色
    C_SIDEBAR = "#2c3e50"       # 侧边栏
    C_SIDEBAR_ACTIVE = "#4a90d9"
    C_PRIMARY = "#4a90d9"
    C_SUCCESS = "#5cb85c"
    C_WARN = "#f0ad4e"
    C_DANGER = "#d9534f"

    _STATUS_COLORS = {
        "idle": ("#eef2f7", "#33475b"),
        "running": ("#fff3cd", "#8a6d00"),
        "ok": ("#e6f4ea", "#1e7e34"),
        "warn": ("#fff3cd", "#8a6d00"),
        "error": ("#fdecea", "#b3261e"),
    }

    def _init_style(self) -> None:
        """统一主题与配色."""
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        self.root.option_add("*Font", ("Microsoft YaHei", 9))
        style.configure("Title.TLabel", font=("Microsoft YaHei", 16, "bold"), foreground="#1f3a5f")
        style.configure("Page.TLabel", font=("Microsoft YaHei", 14, "bold"), foreground="#1f3a5f")
        style.configure("Hint.TLabel", foreground="#8a8a8a", font=("Microsoft YaHei", 8))
        style.configure("TLabelframe.Label", font=("Microsoft YaHei", 9, "bold"), foreground="#33475b")
        style.configure("Primary.TButton", foreground="white", background=self.C_PRIMARY,
                        font=("Microsoft YaHei", 9), padding=(14, 6))
        style.map("Primary.TButton",
                  background=[("active", "#3d7fc4"), ("disabled", "#b9cfe8")],
                  foreground=[("disabled", "#eef4fb")])
        style.configure("Success.TButton", foreground="white", background=self.C_SUCCESS,
                        font=("Microsoft YaHei", 9), padding=(14, 6))
        style.map("Success.TButton",
                  background=[("active", "#4cae4c"), ("disabled", "#aed9ae")],
                  foreground=[("disabled", "#f0faf0")])
        # 通用按钮:统一内边距与字体,避免默认灰
        style.configure("TButton", padding=(12, 6), font=("Microsoft YaHei", 9))
        style.map("TButton",
                  background=[("active", "#e6eef8"), ("disabled", "#f0f0f0")],
                  foreground=[("disabled", "#a0a0a0")])
        # 浅色次级按钮(添加/删除/打开目录/帮助)
        style.configure("Ghost.TButton", foreground="#33475b", background="#f5f7fa")
        style.map("Ghost.TButton",
                  background=[("active", "#e6eef8"), ("disabled", "#f5f7fa")],
                  foreground=[("disabled", "#a0a0a0")])
        # 输入框/下拉框/复选
        style.configure("TEntry", padding=(6, 4))
        style.configure("TCombobox", padding=(4, 3))
        style.configure("TCheckbutton", font=("Microsoft YaHei", 9))

    def _set_status(self, text: str, kind: str = "idle") -> None:
        """更新状态栏文字与配色(kind: idle/running/ok/warn/error)."""
        bg, fg = self._STATUS_COLORS.get(kind, self._STATUS_COLORS["idle"])
        self.status_var.set(text)
        self.status_bar.config(bg=bg, fg=fg)

    def _rbtn(self, parent, text, command, kind="ghost", width=110, height=34):
        """创建自绘圆角按钮."""
        pal = {
            "primary": ("#4a90d9", "#ffffff"),
            "success": ("#5cb85c", "#ffffff"),
            "ghost": ("#eef2f7", "#33475b", "#d9e2ee"),
        }
        if kind == "ghost":
            bg, fg, hov = pal["ghost"]
            return RoundedButton(parent, text, command, bg=bg, fg=fg,
                                 hover_bg=hov, outline="#ccd5e0",
                                 width=width, height=height)
        bg, fg = pal[kind]
        return RoundedButton(parent, text, command, bg=bg, fg=fg,
                             width=width, height=height)

    # ---------------- 页面骨架 ----------------

    def _card(self, parent) -> tk.Frame:
        """白色卡片(浅灰细边框)."""
        return tk.Frame(parent, bg=self.C_CARD, bd=0,
                        highlightbackground="#d5dbe3", highlightcolor="#d5dbe3",
                        highlightthickness=1)

    def _page_header(self, parent: tk.Frame, title: str, subtitle: str = "",
                     right: str = "") -> None:
        head = tk.Frame(parent, bg=self.C_BG)
        head.pack(fill="x", padx=20, pady=(16, 8))
        left = tk.Frame(head, bg=self.C_BG)
        left.pack(side="left")
        tk.Label(left, text=title, font=("Microsoft YaHei", 14, "bold"),
                 fg="#1f3a5f", bg=self.C_BG).pack(anchor="w")
        if subtitle:
            tk.Label(left, text=subtitle, font=("Microsoft YaHei", 8),
                     fg="#8a8a8a", bg=self.C_BG).pack(anchor="w")
        if right:
            tk.Label(head, text=right, font=("Microsoft YaHei", 9),
                     fg="#8a8a8a", bg=self.C_BG).pack(side="right", anchor="e")


    def _build_ui(self) -> None:
        self._init_style()
        self.root.configure(bg=self.C_BG)
        self._current_tab = "run"

        # 顶部标题 + 当天日期
        top = tk.Frame(self.root, bg=self.C_BG)
        top.pack(fill="x", padx=20, pady=(16, 8))
        left = tk.Frame(top, bg=self.C_BG)
        left.pack(side="left")
        tk.Label(left, text="ly-OA 收料单日报", font=("Microsoft YaHei", 16, "bold"),
                 fg="#1f3a5f", bg=self.C_BG).pack(anchor="w")
        tk.Label(left, text="照片识别 · 每日统计 · 一目了然", font=("Microsoft YaHei", 8),
                 fg="#8a8a8a", bg=self.C_BG).pack(anchor="w")
        _today = date.today()
        _week = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"][_today.weekday()]
        tk.Label(top, text=f"{_today.year}年{_today.month}月{_today.day}日 {_week}",
                 font=("Microsoft YaHei", 9), fg="#8a8a8a", bg=self.C_BG).pack(side="right")

        # 四张圆角大卡片选项卡(Canvas 自绘)
        self._card_colors = {"run": "#e74c3c", "report": "#4a90d9",
                             "task": "#5cb85c", "src": "#f0ad4e"}
        self._card_labels = {"run": "执行任务", "report": "上次日报",
                             "task": "定时任务", "src": "数据源车间"}
        self._card_hints = {"run": "跑昨天 / 指定日期 / 汇总表",
                            "report": "最近一次运行结果",
                            "task": "点击设置每日自动运行",
                            "src": "点击管理车间目录"}
        self._card_keys = ["run", "report", "task", "src"]
        self._card_state = {k: ["—", "#8a8a8a", self._card_hints[k]] for k in self._card_keys}
        self.card_bar = tk.Canvas(self.root, height=100, bg=self.C_BG, highlightthickness=0)
        self.card_bar.pack(fill="x", padx=16, pady=(0, 2))
        self.card_bar.bind("<Configure>", lambda e: self._draw_cards())
        self.card_bar.bind("<Button-1>", self._on_card_click)
        self._card_geom: dict[str, tuple[float, float, float, float]] = {}
        self._card_items: dict[str, dict] = {}

        # 内容面板区
        self.panel_area = tk.Frame(self.root, bg=self.C_BG)
        self.panel_area.pack(fill="both", expand=True, padx=20, pady=4)

        # --- 面板: 执行任务 ---
        self.panel_run = tk.Frame(self.panel_area, bg=self.C_BG)
        run_card = self._card(self.panel_run)
        run_card.pack(fill="x", pady=(0, 4))
        qrow = tk.Frame(run_card, bg=self.C_CARD)
        qrow.pack(fill="x", padx=14, pady=12)
        tk.Label(qrow, text="日期:", bg=self.C_CARD).pack(side="left")
        self.date_entry = ttk.Entry(qrow, width=14)
        self.date_entry.pack(side="left", padx=(6, 10))
        self.date_entry.insert(0, (date.today() - timedelta(days=1)).isoformat())
        self.date_entry.bind("<KeyRelease>", lambda e: self._set_card_value(
            "run", self.date_entry.get().strip() or "—"))
        self.run_yesterday_btn = self._rbtn(qrow, "▶ 跑昨天", self._run_yesterday, "success", width=96)
        self.run_yesterday_btn.pack(side="left", padx=(0, 6))
        self.run_day_btn = self._rbtn(qrow, "▶ 跑指定日期", self._run_selected_day, "success", width=112)
        self.run_day_btn.pack(side="left", padx=(0, 6))
        self.summary_btn = self._rbtn(qrow, "生成汇总表", self._generate_summary, "primary", width=104)
        self.summary_btn.pack(side="left")
        tk.Label(qrow, text="格式 2026-08-11", font=("Microsoft YaHei", 8),
                 fg="#8a8a8a", bg=self.C_CARD).pack(side="left", padx=(12, 0))

        # --- 面板: 定时任务 ---
        self.panel_task = tk.Frame(self.panel_area, bg=self.C_BG)
        task_card = self._card(self.panel_task)
        task_card.pack(fill="x", pady=(0, 4))
        trow = tk.Frame(task_card, bg=self.C_CARD)
        trow.pack(fill="x", padx=14, pady=12)
        self.task_enabled = tk.BooleanVar(value=False)
        ttk.Checkbutton(trow, text="启用定时任务", variable=self.task_enabled).pack(side="left")
        tk.Label(trow, text="执行时间", bg=self.C_CARD, fg="#8a8a8a",
                 font=("Microsoft YaHei", 9)).pack(side="left", padx=(16, 6))
        self.task_hour = ttk.Combobox(trow, values=[f"{h:02d}" for h in range(24)],
                                      width=4, state="readonly", font=("Microsoft YaHei", 10, "bold"))
        self.task_hour.pack(side="left")
        tk.Label(trow, text=":", bg=self.C_CARD, fg="#33475b",
                 font=("Microsoft YaHei", 10, "bold")).pack(side="left")
        self.task_minute = ttk.Combobox(trow, values=[f"{m:02d}" for m in range(0, 60, 5)],
                                        width=4, state="readonly", font=("Microsoft YaHei", 10, "bold"))
        self.task_minute.pack(side="left")
        self._rbtn(trow, "应用", self._apply_task, "primary", width=72).pack(side="left", padx=(12, 0))
        self.task_status_lbl = tk.Label(trow, text="未启用", bg="#d5dbe3", fg="#33475b",
                                        font=("Microsoft YaHei", 9, "bold"), padx=12, pady=3)
        self.task_status_lbl.pack(side="right")
        tk.Label(task_card, text="程序将在设定时间以 “ly-oa.exe --auto” 自动运行，完成后发送 Windows 通知。",
                 font=("Microsoft YaHei", 8), bg=self.C_CARD, fg="#8a8a8a",
                 justify="left").pack(anchor="w", padx=14, pady=(0, 12))

        # --- 面板: 数据源车间 ---
        self.panel_src = tk.Frame(self.panel_area, bg=self.C_BG)
        src_card = self._card(self.panel_src)
        src_card.pack(fill="both", expand=True, pady=(0, 4))
        tk.Label(src_card, text="数据源车间设置", font=("Microsoft YaHei", 10, "bold"),
                 bg=self.C_CARD, fg="#33475b").pack(anchor="w", padx=14, pady=(12, 2))
        list_row = tk.Frame(src_card, bg=self.C_CARD)
        list_row.pack(fill="both", expand=True, padx=14, pady=(0, 4))
        self.input_list = tk.Listbox(list_row, height=6, font=("Microsoft YaHei", 9),
                                     relief="solid", borderwidth=1, highlightthickness=0,
                                     selectbackground=self.C_PRIMARY, selectforeground="white")
        self.input_list.pack(side="left", fill="both", expand=True)
        scrollbar = ttk.Scrollbar(list_row, orient="vertical", command=self.input_list.yview)
        scrollbar.pack(side="right", fill="y")
        self.input_list.config(yscrollcommand=scrollbar.set)
        sbtns = tk.Frame(src_card, bg=self.C_CARD)
        sbtns.pack(fill="x", padx=14, pady=(0, 12))
        self._rbtn(sbtns, "＋ 添加", self._add_input_root, "ghost", width=84).pack(side="left", padx=(0, 6))
        self._rbtn(sbtns, "－ 删除", self._remove_input_root, "ghost", width=84).pack(side="left", padx=(0, 10))
        self.save_btn = self._rbtn(sbtns, "保存配置", self._save_config, "primary", width=92)
        self.save_btn.pack(side="left")
        tk.Label(sbtns, text="每个根目录下按“2026年8月11日”这类子目录分天存放照片。",
                 font=("Microsoft YaHei", 8), bg=self.C_CARD, fg="#8a8a8a").pack(side="left", padx=(14, 0))

        # 内部日志缓冲(界面不显示)
        self.log_text = ScrolledText(self.root)

        # 底部工具按钮
        bottom = tk.Frame(self.root, bg=self.C_BG)
        bottom.pack(fill="x", side="bottom", padx=20, pady=(4, 10))
        self._rbtn(bottom, "打开日志目录", self._open_log_dir, "ghost", width=108).pack(side="left", padx=(0, 6))
        self._rbtn(bottom, "打开车间目录", self._open_output_dir, "ghost", width=108).pack(side="left")
        self._rbtn(bottom, "使用说明", self._open_help, "ghost", width=88).pack(side="right", padx=(6, 0))
        self._rbtn(bottom, "命令行帮助", self._show_cli_help, "ghost", width=108).pack(side="right")

        # 状态栏
        self.status_var = tk.StringVar(value="就绪")
        self.status_bar = tk.Label(self.root, textvariable=self.status_var, anchor="w",
                                   font=("Microsoft YaHei", 9), padx=12, pady=5,
                                   bg="#eef2f7", fg="#33475b")
        self.status_bar.pack(fill="x", side="bottom")

        # 定时任务默认时间
        hour, minute = DEFAULT_TASK_TIME.split(":")
        self.task_hour.set(hour)
        self.task_minute.set(minute)
        threading.Thread(target=self._prefetch_task_status, daemon=True).start()

        self._run_btns = [
            self.run_yesterday_btn, self.run_day_btn, self.summary_btn, self.save_btn,
        ]
        self._select_card("run")

    # ---------------- 圆角大卡片绘制 ----------------

    def _round_rect(self, c, x1, y1, x2, y2, r=18, **kw):
        pts = (x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
               x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
               x1, y2, x1, y2 - r, x1, y1 + r, x1, y1)
        return c.create_polygon(pts, smooth=True, **kw)

    def _draw_cards(self) -> None:
        c = self.card_bar
        c.delete("all")
        w = c.winfo_width()
        if w < 60:
            return
        keys = self._card_keys
        pad, gap, h = 8, 12, 88
        tw = (w - pad * 2 - gap * (len(keys) - 1)) // len(keys)
        y1, y2 = 6, 6 + h
        self._card_geom = {}
        self._card_items = {}
        for i, k in enumerate(keys):
            x1 = pad + i * (tw + gap)
            x2 = x1 + tw
            self._card_geom[k] = (x1, y1, x2, y2)
            sel = (k == self._current_tab)
            color = self._card_colors[k]
            self._round_rect(c, x1, y1, x2, y2, r=18,
                             fill="#ffffff",
                             outline=color if sel else "#c9d2dc",
                             width=2 if sel else 1)
            cx = (x1 + x2) // 2
            val_text, val_fg, hint_text = self._card_state[k]
            val = c.create_text(cx, y1 + 24, text=val_text,
                                font=("Microsoft YaHei", 15, "bold"), fill=val_fg)
            c.create_text(cx, y1 + 46, text=f"● {self._card_labels[k]}",
                          font=("Microsoft YaHei", 8, "bold"), fill=color)
            hin = c.create_text(cx, y1 + 66, text=hint_text,
                                font=("Microsoft YaHei", 7), fill="#8a8a8a", width=tw - 20)
            self._card_items[k] = {"value": val, "hint": hin}

    def _on_card_click(self, e) -> None:
        for k, (x1, y1, x2, y2) in self._card_geom.items():
            if x1 <= e.x <= x2 and y1 <= e.y <= y2:
                if k in ("run", "task", "src"):
                    self._select_card(k)
                return

    def _set_card_value(self, key: str, text: str, color: str = "#8a8a8a") -> None:
        self._card_state[key][0] = text
        self._card_state[key][1] = color
        items = self._card_items.get(key)
        if items:
            self.card_bar.itemconfig(items["value"], text=text, fill=color)

    def _set_card_hint(self, key: str, text: str) -> None:
        self._card_state[key][2] = text
        items = self._card_items.get(key)
        if items:
            self.card_bar.itemconfig(items["hint"], text=text)

    def _select_card(self, key: str) -> None:
        """圆角大卡片选项卡:重绘高亮 + 切换下方面板."""
        self._current_tab = key
        self._draw_cards()
        panel_map = {"task": self.panel_task, "src": self.panel_src, "run": self.panel_run}
        target = panel_map.get(key, self.panel_run)
        for p in (self.panel_task, self.panel_src, self.panel_run):
            if p is target:
                p.pack(fill="both", expand=True)
            else:
                p.pack_forget()
        if key == "run":
            self._refresh_dashboard()

    def _last_run_summary(self) -> str | None:
        """从最新日志里取最后一条 [RUN] 汇总行."""
        log_dir = base_dir() / "logs"
        if not log_dir.exists():
            return None
        for f in reversed(sorted(log_dir.glob("ly-oa_*.log"))):
            try:
                lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for line in reversed(lines):
                if "[RUN]" in line:
                    return line
        return None

    def _tail_log(self, n: int) -> str:
        """最近日志文件尾部 n 行."""
        log_dir = base_dir() / "logs"
        if not log_dir.exists():
            return "(暂无日志)"
        buf: list[str] = []
        for f in reversed(sorted(log_dir.glob("ly-oa_*.log"))):
            if len(buf) >= n:
                break
            try:
                fl = f.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            buf = (fl + buf)[-n:]
        return "\n".join(buf) if buf else "(暂无日志)"




    def _refresh_dashboard(self) -> None:
        """刷新四张圆角卡片的值."""
        # 上次日报
        line = self._last_run_summary()
        if line:
            m_ok = re.search(r"ok=(\S+)", line)
            m_fail = re.search(r"fail=(\S+)", line)
            m_y = re.search(r"yellow=(\S+)", line)
            m_date = re.search(r"date=(\S+)", line)
            ok = m_ok.group(1) if m_ok else "?"
            fail = m_fail.group(1) if m_fail else "?"
            y = m_y.group(1) if m_y else "?"
            self._set_card_value("report", f"成{ok} · 败{fail} · 黄{y}",
                                 self.C_SUCCESS if fail == "0" else self.C_WARN)
            d = m_date.group(1) if m_date else ""
            self._set_card_hint("report", f"最近: {d}")
        else:
            self._set_card_value("report", "—")
            self._set_card_hint("report", "暂无运行记录")

        # 定时任务
        try:
            exists = self._task_exists()
        except Exception:
            exists = False
        self._set_card_value("task", "已启用" if exists else "未启用",
                             self.C_SUCCESS if exists else "#8a8a8a")

        # 数据源
        try:
            roots = [p for p in self.cp["paths"].get("input_roots", "").split(",") if p.strip()]
        except Exception:
            roots = []
        self._set_card_value("src", f"{len(roots)} 个")

        # 执行任务(当前选择的日期)
        self._set_card_value("run", self.date_entry.get().strip() or "—")


    def _refresh_inputs(self) -> None:
        self.input_list.delete(0, "end")
        roots = [p.strip() for p in self.cp["paths"].get("input_roots", "").split(",") if p.strip()]
        for r in roots:
            self.input_list.insert("end", r)

    def _to_config_path(self, abs_path: str) -> str:
        """把用户选择的绝对路径尽量转成 ./相对路径,便于移植."""
        try:
            p = Path(abs_path).resolve()
            base = base_dir().resolve()
            rel = p.relative_to(base)
            return f"./{rel.as_posix()}"
        except ValueError:
            return abs_path

    def _add_input_root(self) -> None:
        d = filedialog.askdirectory(title="选择数据源根目录")
        if not d:
            return
        path = self._to_config_path(d)
        self.input_list.insert("end", path)

    def _remove_input_root(self) -> None:
        idx = self.input_list.curselection()
        if idx:
            self.input_list.delete(idx)

    def _save_config(self) -> None:
        roots = [self.input_list.get(i) for i in range(self.input_list.size())]
        self.cp["paths"]["input_roots"] = ", ".join(roots)
        # 日报_dir 不在 UI 暴露，保留原值（若存在）

        self.cfg_path.parent.mkdir(parents=True, exist_ok=True)
        with self.cfg_path.open("w", encoding="utf-8") as f:
            self.cp.write(f)
        self._set_status("配置已保存", "ok")
        self._refresh_dashboard()

    def _open_help(self) -> None:
        help_path = base_dir() / "使用说明.txt"
        if not help_path.exists():
            messagebox.showwarning("提示", f"未找到 {help_path}")
            return
        try:
            os.startfile(str(help_path))
        except Exception as e:
            messagebox.showerror("错误", f"无法打开使用说明: {e}")

    def _show_cli_help(self) -> None:
        """弹出命令行参数帮助."""
        help_text = (
            "ly-OA 命令行参数\n\n"
            "ly-oa.exe\n"
            "  无参数时打开本配置界面。\n\n"
            "ly-oa.exe --day YYYY-MM-DD\n"
            "  手动跑指定日期，扫描 config.ini 中所有数据源。\n\n"
            "ly-oa.exe --auto\n"
            "  跑昨天，用于 Windows 定时任务。\n\n"
            "ly-oa.exe --input <目录> [--date YYYY-MM-DD]\n"
            "  单目录调试，日期优先用 --date，否则从目录名解析。\n\n"
            "ly-oa.exe --gui\n"
            "  强制打开配置界面。\n\n"
            "ly-oa.exe --help\n"
            "  显示本帮助。"
        )
        messagebox.showinfo("帮助", help_text)

    def _open_log_dir(self) -> None:
        d = base_dir() / "logs"
        d.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(d))
        except Exception as e:
            messagebox.showerror("错误", f"无法打开日志目录: {e}")

    def _open_output_dir(self) -> None:
        """打开第一个数据源根目录(日报输出位置)."""
        roots = [p.strip() for p in self.cp["paths"].get("input_roots", "").split(",") if p.strip()]
        if not roots:
            messagebox.showwarning("提示", "未配置数据源根目录，请先添加")
            return
        first = roots[0]
        p = Path(first)
        if not p.is_absolute():
            p = base_dir() / p
        p = p.resolve()
        if not p.exists():
            messagebox.showwarning("提示", f"目录不存在: {p}")
            return
        try:
            os.startfile(str(p))
        except Exception as e:
            messagebox.showerror("错误", f"无法打开目录: {e}")

    def _refresh_task_status(self) -> None:
        exists = self._task_exists()
        self.task_enabled.set(exists)
        if exists:
            self.task_status_lbl.config(text="已启用", bg=self.C_SUCCESS, fg="white")
        else:
            self.task_status_lbl.config(text="未启用", bg="#d5dbe3", fg="#33475b")

    def _task_exists(self) -> bool:
        """定时任务是否存在(30 秒缓存;查询进行中时先返回旧值,不阻塞界面)."""
        now = time.monotonic()
        if now - self._task_cache[0] < 30:
            return self._task_cache[1]
        if self._task_querying.is_set():
            return self._task_cache[1]
        self._task_querying.set()
        try:
            exists = False
            try:
                result = subprocess.run(
                    ["schtasks", "/query", "/tn", DEFAULT_TASK_NAME, "/fo", "list"],
                    capture_output=True, text=True, encoding="gbk", check=False,
                )
                exists = result.returncode == 0 and DEFAULT_TASK_NAME in result.stdout
            except Exception:
                exists = False
            self._task_cache = (time.monotonic(), exists)
            return exists
        finally:
            self._task_querying.clear()

    def _prefetch_task_status(self) -> None:
        """后台查询定时任务状态,完成后刷新界面标签."""
        self._task_exists()  # 填入缓存
        self.root.after(0, self._refresh_task_status)

    def _apply_task(self) -> None:
        exe_path = self._get_exe_path()
        if self.task_enabled.get():
            time_str = f"{self.task_hour.get()}:{self.task_minute.get()}"
            cmd = [
                "schtasks", "/create", "/tn", DEFAULT_TASK_NAME,
                "/tr", f'"{exe_path}" --auto',
                "/sc", "daily", "/st", time_str, "/f",
            ]
            action = "创建"
        else:
            cmd = ["schtasks", "/delete", "/tn", DEFAULT_TASK_NAME, "/f"]
            action = "删除"

        try:
            result = subprocess.run(cmd, capture_output=True, text=True, encoding="gbk", check=False)
            if result.returncode == 0:
                self._set_status(f"定时任务{action}成功", "ok")
                self._task_cache = (0.0, False)  # 失效缓存,立即反映新状态
                self._refresh_task_status()
                self._refresh_dashboard()
            else:
                err = result.stderr.strip() or result.stdout.strip()
                self._set_status(f"定时任务{action}失败: {err}", "error")
                messagebox.showerror("错误", f"定时任务{action}失败:\n{err}")
        except Exception as e:
            self._set_status(f"定时任务{action}失败: {e}", "error")
            messagebox.showerror("错误", str(e))

    def _get_exe_path(self) -> str:
        if getattr(sys, "frozen", False):
            return str(Path(sys.executable).resolve())
        # 开发模式:定位到打包后的 exe 或当前解释器脚本
        exe = base_dir() / "dist" / "ly-oa.exe"
        if exe.exists():
            return str(exe.resolve())
        return str((base_dir() / "run.py").resolve())

    # ------------------------------------------------------------------
    # 手动执行逻辑
    # ------------------------------------------------------------------

    def _is_running(self) -> bool:
        with self._running_lock:
            return self._running_proc is not None and self._running_proc.poll() is None

    def _set_running(self, running: bool) -> None:
        """切换所有运行相关按钮(含概览页快捷按钮)的可用状态."""
        state = "disabled" if running else "normal"
        for b in self._run_btns:
            if b is not None:
                b.config(state=state)

    def _append_log(self, text: str) -> None:
        """线程安全地追加日志到显示区."""
        def _do():
            self.log_text.config(state="normal")
            self.log_text.insert("end", text)
            self.log_text.see("end")
            # 限制最大行数
            lines = int(self.log_text.index("end-1c").split(".")[0])
            if lines > 80:
                self.log_text.delete("1.0", f"{lines - 80}.0")
            self.log_text.config(state="disabled")
        self.root.after(0, _do)

    def _clear_log(self) -> None:
        self.log_text.config(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.config(state="disabled")

    def _run_yesterday(self) -> None:
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        self.date_entry.delete(0, "end")
        self.date_entry.insert(0, yesterday)
        self._run_for_date(yesterday)

    def _run_selected_day(self) -> None:
        date_str = self.date_entry.get().strip()
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", date_str):
            messagebox.showwarning("提示", "日期格式应为 YYYY-MM-DD，例如 2026-08-11")
            return
        self._run_for_date(date_str)

    def _run_for_date(self, date_str: str) -> None:
        if self._is_running():
            messagebox.showwarning("提示", "已有任务正在运行，请等待完成")
            return

        # 先保存配置，确保用最新配置跑
        self._save_config()

        exe_path = self._get_exe_path()
        if getattr(sys, "frozen", False):
            cmd = [exe_path, "--day", date_str, "--no-notify"]
        else:
            # 开发模式：用当前解释器跑模块
            if exe_path.endswith("run.py"):
                cmd = [sys.executable, "-m", "src.main", "--day", date_str, "--no-notify"]
            else:
                cmd = [exe_path, "--day", date_str, "--no-notify"]

        self._clear_log()
        self._append_log(f"开始执行: {' '.join(cmd)}\n")
        self._set_status(f"正在识别 {date_str}…", "running")
        self._set_running(True)
        self._select_card("run")  # 切回执行任务卡片

        def _reader():
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                with self._running_lock:
                    self._running_proc = proc
                for line in proc.stdout:
                    self._append_log(line)
                proc.wait()
            except Exception as e:
                self._append_log(f"\n启动失败: {e}\n")
            finally:
                self.root.after(0, lambda: self._finish_run(date_str))

        threading.Thread(target=_reader, daemon=True).start()





    def _generate_summary(self) -> None:
        """扫描所有数据源目录下的日报,按天汇总车数与总净重,生成一张新表."""
        try:
            cfg = Config.load()
        except Exception as e:
            messagebox.showerror("错误", f"读取配置失败: {e}")
            return

        roots = list(cfg.input_roots)
        if not roots:
            messagebox.showwarning("提示", "未配置数据源根目录，请先在“数据源根目录”中添加。")
            return

        # 弹出参数对话框:时间段 + 两个车间 + 货品名
        params = self._ask_summary_params(roots)
        if params is None:
            return
        start, end, out_ws, in_ws = params

        # 输出到第一个数据源根目录的上一级,文件名按时间段规则
        from .summarize import summary_filename
        out_dir = roots[0].parent
        out_path = out_dir / summary_filename(start, end)

        # 参考模板:用 参考模板 目录下的「统计」汇总模板
        # 注意排除日报模板(文件名含“日统计表”),避免误选
        tpl_dir = base_dir() / "参考模板"
        tpl = None
        if tpl_dir.exists():
            cands = [
                f for f in sorted(tpl_dir.iterdir())
                if not f.name.startswith("~$") and f.suffix == ".xlsx"
                and "统计" in f.name and "日统计表" not in f.name
            ]
            if cands:
                tpl = cands[0]
        if tpl is None:
            messagebox.showwarning("提示", f"未找到统计汇总模板，请把汇总模板放到 {tpl_dir}")
            return

        self._set_status("正在生成汇总表…", "running")
        self._set_running(True)
        self._append_log(f"\n开始生成汇总表: {out_path}\n")

        def _worker():
            try:
                from .summarize import summarize_roots
                n, p = summarize_roots(roots, start, end, out_ws, in_ws, tpl, out_path)
                self.root.after(0, lambda: self._summary_done(n, p, None))
            except Exception as e:
                self.root.after(0, lambda: self._summary_done(0, out_path, e))

        threading.Thread(target=_worker, daemon=True).start()

    def _ask_summary_params(self, roots: list[Path]):
        """弹窗收集时间段和两个车间名.返回 (start, end, out_ws, in_ws) 或 None."""
        win = tk.Toplevel(self.root)
        win.title("生成汇总表")
        win.transient(self.root)
        win.grab_set()
        win.resizable(False, False)

        names = [r.name for r in roots]
        # 默认:第一个车间→发出,第二个(或第一个)→收到
        out_default = names[0] if names else ""
        in_default = names[1] if len(names) > 1 else out_default

        pad = {"padx": 12, "pady": 6}
        tk.Label(win, text="统计时间段", font=("Microsoft YaHei", 10, "bold")).grid(
            row=0, column=0, columnspan=2, sticky="w", **pad)

        tk.Label(win, text="开始日期:", font=("Microsoft YaHei", 9)).grid(row=1, column=0, sticky="e", padx=(12, 6), pady=4)
        start_entry = tk.Entry(win, font=("Microsoft YaHei", 9), width=16)
        start_entry.grid(row=1, column=1, sticky="w", padx=(0, 12), pady=4)
        start_entry.insert(0, (date.today().replace(day=1)).isoformat())

        tk.Label(win, text="结束日期:", font=("Microsoft YaHei", 9)).grid(row=2, column=0, sticky="e", padx=(12, 6), pady=4)
        end_entry = tk.Entry(win, font=("Microsoft YaHei", 9), width=16)
        end_entry.grid(row=2, column=1, sticky="w", padx=(0, 12), pady=4)
        end_entry.insert(0, date.today().isoformat())

        tk.Label(win, text="格式:2026-07-23", fg="gray", font=("Microsoft YaHei", 8)).grid(
            row=3, column=0, columnspan=2, sticky="w", padx=12)

        tk.Label(win, text="车间对应", font=("Microsoft YaHei", 10, "bold")).grid(
            row=4, column=0, columnspan=2, sticky="w", **pad)

        tk.Label(win, text="发出车间(DE列):", font=("Microsoft YaHei", 9)).grid(row=5, column=0, sticky="e", padx=(12, 6), pady=4)
        out_box = ttk.Combobox(win, values=names, width=16, state="readonly")
        out_box.grid(row=5, column=1, sticky="w", padx=(0, 12), pady=4)
        out_box.set(out_default)

        tk.Label(win, text="收到车间(FG列):", font=("Microsoft YaHei", 9)).grid(row=6, column=0, sticky="e", padx=(12, 6), pady=4)
        in_box = ttk.Combobox(win, values=names, width=16, state="readonly")
        in_box.grid(row=6, column=1, sticky="w", padx=(0, 12), pady=4)
        in_box.set(in_default)

        result = {"value": None}

        def _ok():
            try:
                s = datetime.strptime(start_entry.get().strip(), "%Y-%m-%d").date()
                e = datetime.strptime(end_entry.get().strip(), "%Y-%m-%d").date()
            except ValueError:
                messagebox.showwarning("提示", "日期格式应为 YYYY-MM-DD", parent=win)
                return
            if e < s:
                messagebox.showwarning("提示", "结束日期不能早于开始日期", parent=win)
                return
            result["value"] = (s, e, out_box.get(), in_box.get())
            win.destroy()

        btn_frame = tk.Frame(win)
        btn_frame.grid(row=7, column=0, columnspan=2, pady=(8, 12))
        self._rbtn(btn_frame, "生成", _ok, "primary", width=88, height=32).pack(side="left", padx=(0, 8))
        self._rbtn(btn_frame, "取消", win.destroy, "ghost", width=72, height=32).pack(side="left")

        win.wait_window()
        return result["value"]

    def _summary_done(self, n: int, out_path: Path, err: Exception | None) -> None:
        self._set_running(False)
        if err is not None:
            self._set_status(f"汇总失败: {err}", "error")
            self._append_log(f"汇总失败: {err}\n")
            messagebox.showerror("错误", f"生成汇总表失败:\n{err}")
            return
        msg = f"已汇总 {n} 份日报\n输出: {out_path}"
        self._set_status(f"汇总完成: {n} 份日报", "ok")
        self._append_log(f"汇总完成: {msg}\n")
        messagebox.showinfo("汇总完成", msg)
        try:
            os.startfile(str(out_path))
        except Exception:
            pass
        self._refresh_dashboard()

    def _finish_run(self, date_str: str) -> None:
        with self._running_lock:
            proc = self._running_proc
            self._running_proc = None

        self._set_running(False)

        # 尝试从日志文件读取汇总与本次生成的输出文件
        summary = ""
        output_files: list[str] = []
        try:
            cfg = Config.load()
            log_path = cfg.log_dir / f"ly-oa_{date_str.replace('-', '')}.log"
            if log_path.exists():
                with log_path.open("r", encoding="utf-8", errors="replace") as f:
                    lines = f.readlines()
                for line in reversed(lines):
                    if "总计:" in line:
                        summary = line.strip()
                        break
                if not summary and lines:
                    summary = lines[-1].strip()
                # 收集本次生成的输出文件([OUTPUT] 行)
                for line in lines:
                    if "[OUTPUT]" in line:
                        p = line.split("[OUTPUT]", 1)[-1].strip()
                        if p:
                            output_files.append(p)
                output_files = list(dict.fromkeys(output_files))  # 去重保序
        except Exception as e:
            summary = f"无法读取日志汇总: {e}"

        if summary:
            self._set_status(f"{date_str} 完成: {summary}", "ok")
            self._append_log(f"\n完成: {summary}\n")
            messagebox.showinfo("运行完成", f"日期: {date_str}\n{summary}")
            notify("ly-OA 识别完成", f"{date_str}\n{summary}", duration="long")
        else:
            self._set_status(f"{date_str} 运行结束", "warn")
            self._append_log("\n运行结束\n")
            messagebox.showinfo("运行完成", f"日期: {date_str}\n运行已结束，请查看日志或输出目录。")
            notify("ly-OA 运行结束", f"{date_str} 运行已结束，请查看日志或输出目录。")

        # 自动打开本次生成的 Excel 表格
        opened = 0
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


def main() -> None:
    root = tk.Tk()
    app = ConfigApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
