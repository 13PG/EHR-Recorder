"""
High-temperature fire-flood crude-oil ignition thermo-kinetics evaluation
system (Hongrun T9110 paperless recorder front end).

Single full-screen dashboard. All functional areas (communication config,
parameters, probe configuration, pipe cloud map, per-channel curves, data
export) are laid out directly on one page - no navigation pages, no popups
for navigation.

Core acquisition logic (Modbus RTU read + word-swapped float decode in
_connect / _read_channel) is unchanged from the original. The temperature
cloud is interpolated with ordinary Kriging (implemented in _kriging_1d).
"""

import os
import sys
import struct
import threading
from datetime import datetime

import numpy as np
import matplotlib
matplotlib.use("TkAgg")
from matplotlib.figure import Figure
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.patches import Rectangle
from pymodbus.client import ModbusSerialClient

import tkinter as tk
from tkinter import ttk, messagebox, filedialog

matplotlib.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
matplotlib.rcParams["axes.unicode_minus"] = False

APP_TITLE = "高温火驱原油着火热力学特征评价系统"

def _resource_path(rel):
    """Locate a bundled resource - works for `python t9110_cloudmap.py` and for
    a PyInstaller --onefile exe (where bundled files unpack into sys._MEIPASS)."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, rel)


# School badge shown on the left of the title bar. Bundled into the exe via
# build.bat --add-data; resolved by _resource_path so it is found in both modes.
LOGO_PATH = _resource_path("校徽.png")
# Cloud colour-range floor (°C): when the live temperature spread is below this
# value the colour axis is padded symmetrically so small differences look calm
# (smooth); a large spread still maps onto the full ramp (dramatic).
COLOR_MIN_SPAN = 30.0
# Target height (px) of the badge inside the title bar.
LOGO_HEIGHT = 72

# ---- Channel model ----
# T1..T7 : 7 internal pipe temperatures, single middle row (cloud map source)
# T8     : single pipe-wall temperature (external)
# P1, P2 : inlet / outlet pressures
# Channel numbers are configurable at runtime in the probe-config area; the
# values below are only the defaults.
PIPE_TEMP_LABELS = ["T1", "T2", "T3", "T4", "T5", "T6", "T7"]
WALL_TEMP_LABEL = "T8"
PRESSURE_LABELS = ["P1", "P2"]
ALL_LABELS = PIPE_TEMP_LABELS + [WALL_TEMP_LABEL] + PRESSURE_LABELS

DEFAULT_CHANNEL = {
    "T1": 1, "T2": 2, "T3": 3, "T4": 4, "T5": 5, "T6": 6, "T7": 7,
    "T8": 8, "P1": 10, "P2": 11,
}
PROBE_DISPLAY = {
    "T1": "测温1", "T2": "测温2", "T3": "测温3", "T4": "测温4",
    "T5": "测温5", "T6": "测温6", "T7": "测温7",
    "T8": "管壁温度", "P1": "注入压力", "P2": "产出压力",
}

# Cloud-map geometry taken directly from PPT slide 6 (units = PPT inches,
# origin top-left; the cloud axis uses an inverted y so these map 1:1 to the
# drawing). Each rect is (x, y, w, h). The device keeps its full shape: a
# rounded pipe body (filled by the Kriging gradient), end flanges, inlet/outlet
# nozzles, the 7 probes in one middle row, P1/P2 ports, and two thick solid
# connector lines from the ports to the nozzles.
PIPE_BODY_RECT = (2.625, 2.419, 6.551, 1.472)
LEFT_FLANGE = (1.849, 2.023, 0.776, 2.16)
LEFT_NOZZLE = (1.403, 2.647, 0.445, 1.026)
RIGHT_FLANGE = (9.175, 2.023, 0.776, 2.16)
RIGHT_NOZZLE = (9.951, 2.647, 0.445, 1.026)

# 7 temperature probes, single middle row (probe center coordinates).
PIPE_POINTS = {
    "T1": (3.201, 3.108), "T2": (4.074, 3.111), "T3": (5.028, 3.108),
    "T4": (5.840, 3.111), "T5": (6.738, 3.111), "T6": (7.753, 3.111),
    "T7": (8.681, 3.108),
}
PORT_POINTS = {"P1": (0.821, 2.875), "P2": (10.981, 2.875)}
# Thick solid inlet/outlet connector lines (x_start, x_end, y).
CONNECTOR_LINES = [(1.033, 1.742, 3.108), (10.174, 10.883, 3.108)]

CURVE_COLORS = {
    "T1": "#E53935", "T2": "#FB8C00", "T3": "#C9A100", "T4": "#43A047",
    "T5": "#00ACC1", "T6": "#1E88E5", "T7": "#5E35B1",
    "T8": "#8E24AA", "P1": "#000000", "P2": "#546E7A",
}

OTHER_PARAM_LABELS = [
    "岩心孔隙度",
    "岩心渗透率",
    "预留参数1",
    "预留参数2",
    "预留参数3",
]

BG = "#EAF4F4"
PANEL_BG = "#F7FBFB"
ACCENT = "#1565C0"
TITLE_FG = "#0D47A1"


class T9110App:
    def __init__(self, root):
        self.root = root
        self.root.title(APP_TITLE)
        self.root.configure(bg=BG)

        # Open maximized / full screen by default so every area is visible.
        try:
            self.root.state("zoomed")
        except tk.TclError:
            try:
                self.root.attributes("-zoomed", True)
            except tk.TclError:
                self.root.attributes("-fullscreen", True)
        self.root.minsize(1200, 720)
        self.root.bind("<F11>", self._toggle_fullscreen)
        self.root.bind("<Escape>", lambda e: self.root.attributes("-fullscreen", False))
        self._fullscreen = False

        # Communication parameters (editable inline, defaults from spec).
        self.port_var = tk.StringVar(value="COM6")
        self.baud_var = tk.IntVar(value=9600)
        self.slave_var = tk.IntVar(value=1)
        self.interval_var = tk.IntVar(value=2)

        # Display mode for the cloud map: temperature (default) or saturation
        # (saturation is not yet supported; selecting it shows a notice and
        # reverts to temperature).
        self.display_mode = tk.StringVar(value="温度")

        # Per-probe channel assignment and enable/disable state.
        self.probe_channel = {lab: tk.IntVar(value=DEFAULT_CHANNEL[lab])
                              for lab in ALL_LABELS}
        self.probe_enabled = {lab: tk.BooleanVar(value=True) for lab in ALL_LABELS}

        # Live values keyed by label, None when not read / disabled / failed.
        self.values = {lab: None for lab in ALL_LABELS}
        self.other_param_vars = {lab: tk.StringVar(value="0") for lab in OTHER_PARAM_LABELS}

        # Personalized chart state (T1..T7 temperatures drawn together).
        self.history = {lab: [] for lab in ALL_LABELS}
        self.history_start = None

        self.rendering = False
        self.value_labels = {}
        self.logo_photo = None      # keep a reference so the badge is not GC'd

        self._build_styles()
        self._build_ui()

    def _build_styles(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TFrame", background=BG)
        style.configure("Panel.TLabelframe", background=PANEL_BG, borderwidth=2,
                        relief="groove")
        style.configure("Panel.TLabelframe.Label", background=BG,
                        foreground=TITLE_FG, font=("Microsoft YaHei", 10, "bold"))
        style.configure("TLabel", background=PANEL_BG, font=("Microsoft YaHei", 9))
        style.configure("Page.TLabel", background=BG, font=("Microsoft YaHei", 9))
        style.configure("Value.TLabel", background="white", relief="sunken",
                        font=("Consolas", 10), anchor="center")
        style.configure("Accent.TButton", font=("Microsoft YaHei", 9, "bold"))

    def _toggle_fullscreen(self, _event=None):
        self._fullscreen = not self._fullscreen
        self.root.attributes("-fullscreen", self._fullscreen)

    # ----------------------------------------------------------------- UI

    def _build_ui(self):
        self._build_menu()
        self._build_title()

        main = ttk.Frame(self.root)
        main.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        main.grid_columnconfigure(0, weight=0, minsize=300)   # left params
        main.grid_columnconfigure(1, weight=1)                # right content
        main.grid_rowconfigure(0, weight=1)

        self._build_param_panel(main)

        right = ttk.Frame(main)
        right.grid(row=0, column=1, sticky="nsew", padx=(6, 0))
        right.grid_columnconfigure(0, weight=1)
        right.grid_rowconfigure(0, weight=3)   # cloud map (top)
        right.grid_rowconfigure(1, weight=2)   # personalized (bottom)

        self._build_cloudmap_panel(right)
        self._build_personalized_panel(right)

        self.status_var = tk.StringVar(value="就绪")
        status = ttk.Label(self.root, textvariable=self.status_var, style="Page.TLabel",
                           foreground="#555", anchor="w")
        status.pack(fill="x", side="bottom", padx=10, pady=(0, 4))

    def _build_menu(self):
        menubar = tk.Menu(self.root)

        save_menu = tk.Menu(menubar, tearoff=0)
        save_menu.add_command(label="导出为 Excel (*.xlsx)",
                              command=lambda: self.on_export("xlsx"))
        save_menu.add_command(label="导出为 CSV (*.csv)",
                              command=lambda: self.on_export("csv"))
        save_menu.add_command(label="导出为 TXT (*.txt)",
                              command=lambda: self.on_export("txt"))
        menubar.add_cascade(label="保存", menu=save_menu)

        menubar.add_command(label="配置", command=self.on_open_config)
        menubar.add_command(label="通道", command=self.on_open_channel)
        menubar.add_command(label="说明", command=self.on_open_help)

        disp_menu = tk.Menu(menubar, tearoff=0)
        disp_menu.add_radiobutton(label="温度", value="温度",
                                  variable=self.display_mode)
        disp_menu.add_radiobutton(label="饱和度", value="饱和度",
                                  variable=self.display_mode,
                                  command=self._on_select_saturation)
        menubar.add_cascade(label="显示", menu=disp_menu)

        menubar.add_command(label="抓图", command=self.on_snapshot)
        self.root.config(menu=menubar)

    def _build_title(self):
        bar = tk.Frame(self.root, bg=BG)
        bar.pack(fill="x", padx=8, pady=(8, 4))
        bar.grid_columnconfigure(0, weight=1)
        bar.grid_columnconfigure(1, weight=1)
        bar.grid_columnconfigure(2, weight=1)

        # Left: school badge (校徽).
        try:
            from PIL import Image, ImageTk
            img = Image.open(LOGO_PATH)
            scale = LOGO_HEIGHT / float(img.height)
            try:
                resample = Image.Resampling.LANCZOS
            except AttributeError:                   # Pillow < 9.1
                resample = Image.LANCZOS
            img = img.resize((max(1, int(img.width * scale)), LOGO_HEIGHT),
                             resample)
            self.logo_photo = ImageTk.PhotoImage(img)
            tk.Label(bar, image=self.logo_photo, bg=BG).grid(
                row=0, column=0, sticky="w", padx=(10, 0), pady=2)
        except Exception:
            tk.Label(bar, text="[校徽]", bg=BG, fg="#90A4AE",
                     font=("Microsoft YaHei", 10)).grid(
                row=0, column=0, sticky="w", padx=(10, 0))

        # Center: software title.
        tk.Label(bar, text=APP_TITLE, bg=BG, fg=TITLE_FG,
                 font=("Microsoft YaHei", 20, "bold")).grid(
            row=0, column=1, pady=4)

        # Right: intentionally left blank (reserved for future use).
        tk.Label(bar, text="", bg=BG).grid(row=0, column=2)

    # ---- Left: parameters + probe config ----

    def _build_param_panel(self, parent):
        left = ttk.Frame(parent)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 6))

        base = ttk.LabelFrame(left, text="基础参数", style="Panel.TLabelframe")
        base.pack(fill="x", pady=(0, 6))
        base_rows = [
            ("管壁温度", "T8", "°C"),
            ("注入压力", "P1", "MPa"),
            ("产出压力", "P2", "MPa"),
        ]
        for r, (name, label, unit) in enumerate(base_rows):
            ttk.Label(base, text=name + "：").grid(row=r, column=0, sticky="e",
                                                       padx=(8, 2), pady=3)
            val = ttk.Label(base, text="--", style="Value.TLabel", width=9)
            val.grid(row=r, column=1, padx=2, pady=3, sticky="ew")
            ttk.Label(base, text=unit).grid(row=r, column=2, sticky="w", padx=(2, 8))
            self.value_labels[label] = val
        base.grid_columnconfigure(1, weight=1)

        other = ttk.LabelFrame(left, text="其他参数", style="Panel.TLabelframe")
        other.pack(fill="x", pady=(0, 6))
        for r, label in enumerate(OTHER_PARAM_LABELS):
            ttk.Label(other, text=label + "：").grid(row=r, column=0, sticky="e",
                                                         padx=(8, 2), pady=2)
            tk.Entry(other, textvariable=self.other_param_vars[label], width=10,
                     font=("Consolas", 9)).grid(row=r, column=1, padx=2, pady=2, sticky="ew")
        ttk.Button(other, text="修改值", command=self.on_apply_other_params,
                   style="Accent.TButton").grid(row=len(OTHER_PARAM_LABELS), column=0,
                                                 columnspan=2, pady=5)
        other.grid_columnconfigure(1, weight=1)

    # ---- Menu actions ----

    def on_open_config(self):
        # Communication parameters, moved out of the left panel into this menu
        # sub-window. Edited on temporary copies; 应用 writes them back live.
        win = tk.Toplevel(self.root)
        win.title("通讯配置")
        win.transient(self.root)
        win.grab_set()
        win.configure(bg=BG)
        win.resizable(False, False)

        ttk.Label(win, text="设置与 T9110 记录仪的串口通讯参数。",
                  style="Page.TLabel").pack(padx=12, pady=(10, 6))

        body = ttk.Frame(win)
        body.pack(padx=12, pady=4)
        tmp = {
            "port": tk.StringVar(value=self.port_var.get()),
            "baud": tk.IntVar(value=self.baud_var.get()),
            "slave": tk.IntVar(value=self.slave_var.get()),
            "interval": tk.IntVar(value=self.interval_var.get()),
        }
        rows = [("端口:", tmp["port"]), ("波特率:", tmp["baud"]),
                ("通讯地址:", tmp["slave"]), ("刷新(s):", tmp["interval"])]
        for r, (lab, var) in enumerate(rows):
            ttk.Label(body, text=lab).grid(row=r, column=0, sticky="e",
                                           padx=(8, 2), pady=3)
            tk.Entry(body, textvariable=var, width=12,
                     font=("Consolas", 9)).grid(row=r, column=1, padx=2, pady=3,
                                                sticky="ew")

        btns = tk.Frame(win, bg=BG)
        btns.pack(fill="x", padx=12, pady=(6, 12))
        tk.Button(btns, text="取消", width=8,
                  command=win.destroy).pack(side="left", padx=4)
        tk.Button(btns, text="应用", width=8, bg=ACCENT, fg="white",
                  command=lambda: self._apply_config(tmp, win)
                  ).pack(side="right", padx=4)

        self._center_window(win)

    def _apply_config(self, tmp, win):
        self.port_var.set(tmp["port"].get())
        self.baud_var.set(tmp["baud"].get())
        self.slave_var.set(tmp["slave"].get())
        self.interval_var.set(tmp["interval"].get())
        win.destroy()
        self.status_var.set("通讯配置已应用")

    def on_open_channel(self):
        # Sub-window holding the probe config moved out of the main left panel.
        win = tk.Toplevel(self.root)
        win.title("通道配置（探头映射 / 开关）")
        win.transient(self.root)
        win.grab_set()
        win.configure(bg=BG)
        win.resizable(False, False)

        ttk.Label(
            win,
            text="为每个探头分配 Modbus 通道并选择是否启用（关闭的测温探头将由克里金插值自动补全）。",
            style="Page.TLabel", wraplength=460,
        ).pack(padx=12, pady=(10, 6))

        body = ttk.Frame(win)
        body.pack(padx=12, pady=4)
        # Temporary copies so 取消 leaves the live config untouched.
        tmp_ch = {lab: tk.IntVar(value=self.probe_channel[lab].get())
                  for lab in ALL_LABELS}
        tmp_en = {lab: tk.BooleanVar(value=self.probe_enabled[lab].get())
                  for lab in ALL_LABELS}
        for c, head in enumerate(("点位", "通道", "启用")):
            ttk.Label(body, text=head,
                      font=("Microsoft YaHei", 9, "bold")).grid(
                row=0, column=c, padx=8, pady=(2, 4))
        for r, label in enumerate(ALL_LABELS, start=1):
            ttk.Label(body, text=f"{label}  {PROBE_DISPLAY[label]}").grid(
                row=r, column=0, sticky="w", padx=8, pady=1)
            tk.Spinbox(body, from_=1, to=64, width=4, font=("Consolas", 9),
                       textvariable=tmp_ch[label]).grid(
                row=r, column=1, padx=8, pady=1)
            tk.Checkbutton(body, variable=tmp_en[label], bg=PANEL_BG,
                           activebackground=PANEL_BG).grid(
                row=r, column=2, padx=8, pady=1)

        btns = tk.Frame(win, bg=BG)
        btns.pack(fill="x", padx=12, pady=(6, 12))
        tk.Button(btns, text="取消", width=8,
                  command=win.destroy).pack(side="left", padx=4)
        tk.Button(btns, text="应用", width=8, bg=ACCENT, fg="white",
                  command=lambda: self._apply_channel(tmp_ch, tmp_en, win)
                  ).pack(side="right", padx=4)

        self._center_window(win)

    def _apply_channel(self, tmp_ch, tmp_en, win):
        for lab in ALL_LABELS:
            self.probe_channel[lab].set(tmp_ch[lab].get())
            self.probe_enabled[lab].set(tmp_en[lab].get())
        self._on_probe_config_changed()
        win.destroy()
        self.status_var.set("通道配置已应用")

    def on_open_help(self):
        win = tk.Toplevel(self.root)
        win.title("软件使用说明")
        win.transient(self.root)
        win.grab_set()
        win.configure(bg=BG)

        txt = tk.Text(win, width=68, height=24, wrap="word",
                      font=("Microsoft YaHei", 10), padx=14, pady=12,
                      relief="flat", bg=PANEL_BG, borderwidth=0)
        txt.pack(fill="both", expand=True, padx=10, pady=(10, 4))
        help_text = (
            "【软件简介】\n"
            "高温火驱原油着火热力学特征评价系统，基于虹润 T9110 无纸记录仪与 K 型热电偶，"
            "通过 RS485 / Modbus RTU 实时采集温度与压力，并用克里金插值生成管道温度云图。\n\n"
            "【基本操作】\n"
            "1. 在左侧『通讯配置』中确认端口（默认 COM6）、波特率、通讯地址与刷新间隔。\n"
            "2. 点击菜单『通道』，为每个探头分配 Modbus 通道并勾选启用；关闭的测温探头由克里金插值自动补全。\n"
            "3. 点击云图区『开始渲染』，按钮置灰，实时云图与曲线开始刷新；『停止渲染』可暂停。\n"
            "4. 个性化展示区单选某个通道，查看其数值随时间的变化曲线。\n\n"
            "【菜单说明】\n"
            "• 保存：将当前实时数据导出为 Excel / CSV / TXT。\n"
            "• 通道：打开探头通道配置子窗口（取消 / 应用）。\n"
            "• 说明：本使用说明窗口。\n"
            "• 显示：切换温度或饱和度显示（饱和度当前暂不支持）。\n"
            "• 抓图：将当前界面保存为 PNG 图片。\n\n"
            "【通道映射（默认）】\n"
            "T1–T7：管道内 7 点温度（云图数据源）；T8：管壁温度；P1：注入压力；P2：产出压力。\n"
            "通道 n 的实时值读取自输入寄存器 2(n-1)（功能码 04，每通道 2 寄存器，"
            "32 位 IEEE754 浮点，字交换 CD AB）。\n\n"
            "【提示】\n"
            "当所有已启用通道均读取失败时，将弹出通讯异常提示，请检查端口 / 波特率 / 通讯地址是否正确。"
        )
        txt.insert("1.0", help_text)
        txt.config(state="disabled")

        tk.Button(win, text="知晓", width=10, bg=ACCENT, fg="white",
                  command=win.destroy).pack(side="right", padx=14, pady=(4, 12))
        self._center_window(win)

    def _on_select_saturation(self):
        messagebox.showinfo("提示", "当前实验暂不支持饱和度显示。")
        self.display_mode.set("温度")

    def on_snapshot(self):
        path = filedialog.asksaveasfilename(
            title="保存界面截图", defaultextension=".png",
            initialfile="T9110_snapshot_"
            + datetime.now().strftime("%Y%m%d_%H%M%S") + ".png",
            filetypes=[("PNG 图片", "*.png")])
        if not path:
            return
        try:
            from PIL import ImageGrab
        except ImportError:
            messagebox.showerror("缺少依赖",
                                 "抓图需要 Pillow，请执行：\npip install Pillow")
            return
        self.root.update_idletasks()
        x = self.root.winfo_rootx()
        y = self.root.winfo_rooty()
        w = self.root.winfo_width()
        h = self.root.winfo_height()
        try:
            ImageGrab.grab(bbox=(x, y, x + w, y + h), all_screens=True).save(path)
        except Exception as e:
            messagebox.showerror("抓图失败", str(e))
            return
        self.status_var.set("截图已保存：" + os.path.basename(path))

    def _center_window(self, win):
        win.update_idletasks()
        sw, sh = win.winfo_width(), win.winfo_height()
        gx = (win.winfo_screenwidth() - sw) // 2
        gy = (win.winfo_screenheight() - sh) // 2
        win.geometry(f"+{gx}+{gy}")

    def _on_probe_config_changed(self):
        # Reflect enable/disable immediately (grey markers, refilled cloud) and
        # drop any stopped channel from the personalized curve right away.
        self._draw_device(with_cloud=self.rendering)
        self._render_personalized()

    # ---- Center: pipe cloud map ----

    def _build_cloudmap_panel(self, parent):
        center = ttk.LabelFrame(parent, text="云图区（测温）",
                                style="Panel.TLabelframe")
        center.grid(row=0, column=0, sticky="nsew", pady=(0, 6))

        btns = tk.Frame(center, bg=PANEL_BG)
        btns.pack(side="bottom", fill="x", padx=6, pady=(0, 8))
        self.start_btn = ttk.Button(btns, text="开始渲染",
                                    command=self.on_start_render, style="Accent.TButton")
        self.start_btn.pack(side="left", padx=10, pady=4)
        self.stop_btn = ttk.Button(btns, text="停止渲染",
                                   command=self.on_stop_render, state="disabled",
                                   style="Accent.TButton")
        self.stop_btn.pack(side="left", padx=10, pady=4)

        self.cloud_fig = Figure(figsize=(8, 3.4), dpi=100, facecolor=PANEL_BG)
        self.cloud_ax = self.cloud_fig.add_subplot(111)
        self.cloud_canvas = FigureCanvasTkAgg(self.cloud_fig, master=center)
        self.cloud_canvas.get_tk_widget().pack(side="top", fill="both",
                                               expand=True, padx=6, pady=4)
        self._draw_device(with_cloud=False)

    # ---- Right: personalized display ----

    def _build_personalized_panel(self, parent):
        right = ttk.LabelFrame(parent, text="个性化展示",
                               style="Panel.TLabelframe")
        right.grid(row=1, column=0, sticky="nsew")

        # Canvas fills the whole panel - no header text or export button here
        # (export lives in the 保存 menu). Larger figure + tight margins give
        # the T1-T7 curves as much room as possible.
        self.curve_fig = Figure(figsize=(6.5, 4.8), dpi=100, facecolor=PANEL_BG)
        self.curve_ax = self.curve_fig.add_subplot(111)
        self._draw_curve_placeholder()
        self.curve_canvas = FigureCanvasTkAgg(self.curve_fig, master=right)
        self.curve_canvas.get_tk_widget().pack(fill="both", expand=True, padx=4, pady=4)

    def _draw_curve_placeholder(self):
        self.curve_ax.clear()
        self.curve_ax.text(0.5, 0.5,
                           "开始渲染后显示 T1–T7 温度随时间变化曲线",
                           ha="center", va="center", fontsize=10, color="gray",
                           transform=self.curve_ax.transAxes)
        self.curve_ax.set_xticks([])
        self.curve_ax.set_yticks([])

    # ----------------------------------------------------- Modbus core
    # (Unchanged acquisition logic carried over from the original program.)

    def _connect(self):
        client = ModbusSerialClient(
            port=self.port_var.get(),
            baudrate=self.baud_var.get(),
            bytesize=8, stopbits=1, parity="N", timeout=3,
        )
        if not client.connect():
            raise ConnectionError(f"Cannot connect to {self.port_var.get()}")
        return client

    def _read_channel(self, client, ch):
        addr = 2 * (ch - 1)
        result = client.read_input_registers(
            address=addr, count=2, device_id=self.slave_var.get()
        )
        if result.isError():
            raise IOError(f"CH{ch} error: {result}")
        r = result.registers
        raw = struct.pack(">HH", r[1], r[0])
        return struct.unpack(">f", raw)[0]

    def _read_all(self):
        readings = {}
        errors = []
        client = self._connect()
        try:
            for label in ALL_LABELS:
                if not self.probe_enabled[label].get():
                    readings[label] = None      # disabled probe -> no reading
                    continue
                ch = self.probe_channel[label].get()
                try:
                    readings[label] = self._read_channel(client, ch)
                except Exception as e:
                    errors.append(str(e))
                    readings[label] = None
        finally:
            client.close()
        return readings, errors

    # ----------------------------------------------------- Kriging

    def _kriging_1d(self, xs, vs, xq):
        # Ordinary Kriging in 1D (along the pipe length) with a Gaussian
        # variogram. Returns the estimated value at each query position xq.
        xs = np.asarray(xs, dtype=float)
        vs = np.asarray(vs, dtype=float)
        xq = np.asarray(xq, dtype=float)
        n = len(xs)
        if n == 1:
            return np.full_like(xq, vs[0])

        span = xs.max() - xs.min()
        # Correlation range set a bit beyond the total span so neighbouring
        # probes blend gently - smooth transitions between close temperatures,
        # while steep gradients between distant probes are still resolved.
        a = span * 1.3 if span > 0 else 1.0    # correlation range
        nugget = 1e-6

        def vario(h):
            return (1.0 - np.exp(-(h ** 2) / (a ** 2))) + nugget * (h > 0)

        H = np.abs(xs[:, None] - xs[None, :])
        A = np.ones((n + 1, n + 1))
        A[:n, :n] = vario(H)
        A[n, n] = 0.0

        Hq = np.abs(xq[:, None] - xs[None, :])  # (Q, n)
        B = np.ones((n + 1, len(xq)))
        B[:n, :] = vario(Hq).T
        try:
            W = np.linalg.solve(A, B)
        except np.linalg.LinAlgError:
            W = np.linalg.lstsq(A, B, rcond=None)[0]
        w = W[:n, :]                             # (n, Q)
        return (w * vs[:, None]).sum(axis=0)

    # ----------------------------------------------------- Rendering

    def _draw_device(self, with_cloud):
        # Faithful reproduction of the PPT slide-6 cloud diagram: rounded pipe
        # body filled by the Kriging gradient, end flanges + inlet/outlet
        # nozzles, the 7 probes in one middle row, P1/P2 ports, and two thick
        # solid connector lines. (No pipe-wall box - it lives in the left panel.)
        self.cloud_fig.clear()
        ax = self.cloud_fig.add_subplot(111)
        self.cloud_ax = ax
        # Tight limits + free aspect so the device fills the whole area. The
        # bottom bound includes the flange bottom (y=4.183) so nothing is cut.
        ax.set_xlim(0.45, 11.35)
        ax.set_ylim(4.30, 1.88)      # inverted y -> top-left origin, like PPT
        ax.set_aspect("auto")
        ax.set_facecolor("white")
        ax.axis("off")
        # Solid white background so nothing renders dark in any backend.
        ax.add_patch(Rectangle((0.45, 1.88), 10.9, 2.42, fc="white", ec="none",
                               zorder=0))

        bx, by, bw, bh = PIPE_BODY_RECT

        # End flanges + inlet/outlet nozzles (behind the body).
        for (x, y, w, h) in (LEFT_FLANGE, RIGHT_FLANGE):
            ax.add_patch(Rectangle((x, y), w, h, fc="#CFD8DC", ec="#37474F",
                                   lw=1.5, zorder=3))
        for (x, y, w, h) in (LEFT_NOZZLE, RIGHT_NOZZLE):
            ax.add_patch(Rectangle((x, y), w, h, fc="#B0BEC5", ec="#37474F",
                                   lw=1.5, zorder=3))

        # Kriging gradient inside the pipe body (sharp-rect extent; no clip).
        if with_cloud:
            self._fill_cloud(ax, bx, by, bw, bh)

        # Pipe body outline on top of the gradient.
        ax.add_patch(Rectangle((bx, by), bw, bh, fill=False, ec="#222222",
                               lw=2.2, zorder=6))

        # Thick solid inlet / outlet connector lines (ports -> nozzles).
        for (x1l, x2l, yl) in CONNECTOR_LINES:
            ax.plot([x1l, x2l], [yl, yl], color="#111111", linewidth=4,
                    solid_capstyle="round", zorder=5)

        # 7 temperature probes in one middle row.
        for i, label in enumerate(PIPE_TEMP_LABELS, start=1):
            px, py = PIPE_POINTS[label]
            self._draw_marker(ax, px, py, str(i), label, "°C",
                              with_value=with_cloud, above=True)

        # Inlet / outlet pressure ports.
        for label in PRESSURE_LABELS:
            px, py = PORT_POINTS[label]
            self._draw_marker(ax, px, py, label, label, "MPa",
                              with_value=with_cloud, above=False, port=True)

        self.cloud_fig.tight_layout(pad=0.4)
        self.cloud_canvas.draw()

    def _fill_cloud(self, ax, bx, by, bw, bh):
        # Column-constant cloud inside the pipe body: each probe temperature
        # fills its whole vertical column; values between probes are Kriging-
        # interpolated along x and held constant beyond the end probes.
        xs, vs = [], []
        for label in PIPE_TEMP_LABELS:
            if not self.probe_enabled[label].get():
                continue                         # disabled -> Kriging fills it
            v = self.values.get(label)
            if v is None:
                continue
            xs.append(PIPE_POINTS[label][0])
            vs.append(v)
        if not xs:
            return

        order = np.argsort(xs)
        xs = np.asarray(xs)[order]
        vs = np.asarray(vs)[order]

        xi = np.linspace(bx, bx + bw, 360)
        xq = np.clip(xi, xs.min(), xs.max())     # hold end values at the edges
        line = self._kriging_1d(xs, vs, xq)
        Zi = np.tile(line, (2, 1))               # column-constant field

        vmin, vmax = float(vs.min()), float(vs.max())
        # Colour-range floor: a small temperature spread is padded symmetrically
        # so it occupies only a narrow slice of the ramp (smooth / calm); a
        # large spread keeps the full dramatic range. This is what stops two
        # close probes from showing a big colour jump.
        if (vmax - vmin) < COLOR_MIN_SPAN:
            mid = (vmin + vmax) / 2.0
            vmin = mid - COLOR_MIN_SPAN / 2.0
            vmax = mid + COLOR_MIN_SPAN / 2.0

        im = ax.imshow(Zi, extent=[bx, bx + bw, by, by + bh], origin="lower",
                       aspect="auto", cmap="jet", vmin=vmin, vmax=vmax,
                       interpolation="bilinear", zorder=2)
        self.cloud_fig.colorbar(im, ax=ax, label="温度 (°C)", shrink=0.7,
                                pad=0.015, fraction=0.045)

    def _draw_marker(self, ax, x, y, text, label, unit, with_value, above,
                     port=False):
        enabled = self.probe_enabled[label].get()
        if not enabled:
            face = "#CFD8DC"
        elif port:
            face = "#FFE082"
        else:
            face = "white"
        ax.plot(x, y, "o", markersize=16, markerfacecolor=face,
                markeredgecolor="#263238", markeredgewidth=1.4, zorder=8)
        ax.text(x, y, text, ha="center", va="center", fontsize=8,
                fontweight="bold", color="#263238", zorder=9)
        if with_value:
            v = self.values.get(label)
            if not enabled:
                txt = "关闭"
            elif v is None:
                txt = "--"
            else:
                txt = f"{v:.1f}{unit}"
            dy = 16 if above else -16
            ax.annotate(txt, (x, y), textcoords="offset points", xytext=(0, dy),
                        ha="center", va="center", fontsize=7, fontweight="bold",
                        color="white",
                        bbox=dict(boxstyle="round,pad=0.2", fc="black", alpha=0.75),
                        zorder=9)

    def _render_personalized(self):
        ax = self.curve_ax
        ax.clear()
        if self.history_start is None:
            self._draw_curve_placeholder()
            self.curve_canvas.draw()
            return

        drawn = False
        for label in PIPE_TEMP_LABELS:            # T1..T7 temperatures only
            if not self.probe_enabled[label].get():
                continue                          # channel stopped -> not shown
            series = self.history.get(label, [])
            if not series:
                continue
            ts = [p[0] for p in series]
            ys = [p[1] for p in series]
            ax.plot(ts, ys, color=CURVE_COLORS[label], linewidth=2.2, label=label)
            drawn = True

        if drawn:
            ax.set_title("T1–T7 温度随时间变化", fontsize=10, fontweight="bold")
            ax.legend(loc="best", fontsize=8, ncol=2)
        else:
            ax.text(0.5, 0.5, "暂无可显示的通道数据",
                    ha="center", va="center", fontsize=10, color="gray",
                    transform=ax.transAxes)

        ax.set_xlabel("时间 / mins")
        ax.set_ylabel("温度 / °C")
        ax.grid(True, alpha=0.3)
        self.curve_fig.tight_layout()
        self.curve_canvas.draw()

    def _update_indicators(self):
        for label, widget in self.value_labels.items():
            v = self.values.get(label)
            widget.config(text=("--" if v is None else f"{v:.2f}"))

    # ----------------------------------------------------- Actions

    def on_apply_other_params(self):
        bad = []
        for label, var in self.other_param_vars.items():
            try:
                float(var.get())
            except ValueError:
                bad.append(label)
        if bad:
            messagebox.showwarning("参数无效",
                                   "以下参数不是有效数字：\n" + "\n".join(bad))
            return
        self.status_var.set("其他参数已保存")

    def on_start_render(self):
        if self.rendering:
            return
        self.history = {lab: [] for lab in ALL_LABELS}
        self.history_start = datetime.now()
        self.values = {lab: None for lab in ALL_LABELS}
        self._render_personalized()
        self._draw_device(with_cloud=False)

        self.rendering = True
        self.start_btn.config(state="disabled")
        self.stop_btn.config(state="normal")
        self.status_var.set("正在读取通道数据...")
        self._refresh_tick()

    def on_stop_render(self):
        self.rendering = False
        self.start_btn.config(state="normal")
        self.stop_btn.config(state="disabled")
        self.status_var.set("已停止渲染")

    def _refresh_tick(self):
        if not self.rendering:
            return

        def work():
            try:
                readings, errors = self._read_all()
                self.root.after(0, lambda: self._on_tick_done(readings, errors))
            except Exception as e:
                self.root.after(0, lambda err=e: self._on_tick_error(err))

        threading.Thread(target=work, daemon=True).start()

    def _on_tick_done(self, readings, errors):
        if not self.rendering:
            return

        # Error popup only when at least one probe is enabled yet every reading
        # failed (a real communication problem).
        any_enabled = any(self.probe_enabled[l].get() for l in ALL_LABELS)
        if any_enabled and all(v is None for v in readings.values()):
            self.rendering = False
            self.start_btn.config(state="normal")
            self.stop_btn.config(state="disabled")
            messagebox.showerror(
                "通讯异常",
                "所有通道均未获取到数据，请检查通讯配置（端口/波特率/地址）。")
            self.status_var.set("错误：所有通道读取失败")
            return

        self.values = readings
        t_min = (datetime.now() - self.history_start).total_seconds() / 60.0
        for label, v in readings.items():
            if v is not None:
                self.history[label].append((t_min, v))

        self._update_indicators()
        self._draw_device(with_cloud=True)
        self._render_personalized()

        now = datetime.now().strftime("%H:%M:%S")
        got = sum(1 for v in readings.values() if v is not None)
        msg = f"实时渲染中 | {got}/{len(ALL_LABELS)} 通道 | {now}"
        if errors:
            msg += f" | {len(errors)} 个读取错误"
        self.status_var.set(msg)
        self.root.after(max(self.interval_var.get(), 1) * 1000, self._refresh_tick)

    def _on_tick_error(self, error):
        self.rendering = False
        self.start_btn.config(state="normal")
        self.stop_btn.config(state="disabled")
        messagebox.showerror("通讯错误", str(error))
        self.status_var.set(f"错误：{error}")

    def on_export(self, fmt="xlsx"):
        fmt = fmt.lower()
        if all(len(s) == 0 for s in self.history.values()):
            messagebox.showwarning("无数据", "当前没有可导出的实时数据。")
            return

        ext = {"xlsx": ".xlsx", "csv": ".csv", "txt": ".txt"}[fmt]
        kind = {"xlsx": "Excel", "csv": "CSV", "txt": "TXT"}[fmt]
        default = "T9110_data_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ext
        path = filedialog.asksaveasfilename(
            title=f"导出数据 ({kind})", defaultextension=ext,
            initialfile=default, filetypes=[(kind, "*" + ext)])
        if not path:
            return
        try:
            if fmt == "xlsx":
                self._export_xlsx(path)
            else:
                # CSV uses commas; TXT uses tab columns - both are UTF-8-BOM
                # (Excel-friendly) with one block per channel.
                self._export_text(path, "," if fmt == "csv" else "\t")
        except Exception as e:
            messagebox.showerror("导出失败", str(e))
            return
        self.status_var.set("已导出：" + os.path.basename(path))
        messagebox.showinfo("导出成功", "数据已导出到：\n" + path)

    def _export_xlsx(self, path):
        from openpyxl import Workbook
        wb = Workbook()
        wb.remove(wb.active)
        for label in ALL_LABELS:
            ws = wb.create_sheet(title=label)
            ws.append(["时间 (mins)", "数值"])
            for t_min, v in self.history[label]:
                ws.append([round(t_min, 4), v])
        wb.save(path)

    def _export_text(self, path, delim):
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            for label in ALL_LABELS:
                f.write(f"{label}  ({PROBE_DISPLAY[label]})\n")
                f.write(f"时间(mins){delim}数值\n")
                for t_min, v in self.history[label]:
                    f.write(f"{t_min:.4f}{delim}{v}\n")
                f.write("\n")


def main():
    # Declare per-process DPI awareness BEFORE creating the Tk root. On High-DPI
    # / scaled Windows displays this makes window coordinates match physical
    # pixels, so a full-window screen capture (抓图) grabs the whole window
    # instead of only its top-left corner.
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)   # Win 8.1+
        except (AttributeError, OSError):
            ctypes.windll.user32.SetProcessDPIAware()        # older fallback
    except Exception:
        pass

    root = tk.Tk()
    T9110App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
