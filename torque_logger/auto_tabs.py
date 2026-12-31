# -*- coding: utf-8 -*-
"""
电批控制器 / 测试方案管理 / 电批型号库 / 测试结果 页签, 以及自动化测试窗口
"""
import os
import re
import statistics
import sys
import time
import tkinter as tk
import tkinter.font as tkfont
from datetime import datetime
from tkinter import ttk, filedialog, messagebox, simpledialog

import station_store

# 自动化把「扭矩校准 + 老化测试」串成一次流程: 校准可关闭, 关闭后直接老化。
CALIB_LABEL = "扭矩校准"
AGING_LABEL = "老化测试"
FLOW_BOTH = f"{CALIB_LABEL} → {AGING_LABEL}"
# 参数区按钮字体(与正文同号)与内边距, 保证字号足够大、容易点击
_BTN_FONT = ("Microsoft YaHei", 10)
_BTN_PADX = 5
_BTN_PADY = 2
# 老化目标数量上限(手工编排: 目标太多无实际意义, 但远高于原先只能看到 5 个)
AGING_TARGET_MAX = 20


def _btn(parent, text, cmd=None, **kw):
    """参数区经典按钮: 宽度自适应文字, 不会像 vista 主题按钮那样被撑到 113px,
    同时保留足够大的字号与内边距, 便于点击。"""
    b = tk.Button(parent, text=text, font=_BTN_FONT,
                  padx=_BTN_PADX, pady=_BTN_PADY, **kw)
    if cmd is not None:
        b.configure(command=cmd)
    return b
# 启动方式与控制器菜单一一对应(顺序即寄存器取值 0~6)
START_MODES = [("IO端口", 0), ("RS485通讯", 1), ("按压启动", 2),
               ("正反启动", 3), ("下压启动", 4), ("IO/下压启动", 5),
               ("IO/按压启动", 6)]
START_MODE_TEXT = {v: t for t, v in START_MODES}
START_MODE_BY_TEXT = dict(START_MODES)


def app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def _f(var, default=0.0):
    try:
        return float(str(var.get()).strip())
    except Exception:
        return default


def _i(var, default=0):
    try:
        return int(float(str(var.get()).strip()))
    except Exception:
        return default


ADMIN_PASSWORD = "123456"


def _app_root(widget):
    """取 Tk 主窗口(密码框/提示框统一挂在主窗口上, 避免被其它弹窗压住)"""
    try:
        return widget._root()
    except Exception:
        return widget.winfo_toplevel()


def _all_popups(root):
    """列出当前所有弹出框(Toplevel), 不含主窗口"""
    out = []

    def walk(w):
        try:
            kids = w.winfo_children()
        except Exception:
            return
        for c in kids:
            if isinstance(c, tk.Toplevel):
                out.append(c)
            walk(c)

    walk(root)
    return out


def hide_popups(widget):
    """临时隐藏所有弹出框(如系列管理/型号编辑), 返回(隐藏列表, 原持有 grab 的窗口)"""
    hidden, grabbed = [], None
    for t in _all_popups(_app_root(widget)):
        try:
            if not t.winfo_exists() or not t.winfo_viewable():
                continue
            if t.grab_current() == t:
                grabbed = t
            t.withdraw()
            hidden.append(t)
        except Exception:
            continue
    return hidden, grabbed


def restore_popups(hidden, grabbed):
    """恢复被 hide_popups 隐藏的弹出框"""
    for t in hidden:
        try:
            t.deiconify()
            t.lift()
            if t is grabbed:
                t.grab_set()
        except Exception:
            continue


def ask_admin(parent, action):
    """型号库等敏感操作前要求输入管理员密码。
    弹出密码框时先把其它弹窗(系列管理/型号编辑等)隐藏, 确认后再恢复显示,
    保证密码框不会被它们遮挡。"""
    win = parent.winfo_toplevel() if hasattr(parent, "winfo_toplevel") else parent
    root = _app_root(parent)
    hidden, grabbed = hide_popups(parent)
    try:
        pwd = simpledialog.askstring(
            "管理员确认", f"{action}\n\n请输入管理员密码:", show="*", parent=root)
    finally:
        restore_popups(hidden, grabbed)
    if pwd is None:
        return False
    if pwd.strip() != ADMIN_PASSWORD:
        target = win if getattr(win, "winfo_exists", None) and win.winfo_exists() \
            else root
        messagebox.showwarning("密码错误", "管理员密码不正确，操作已取消。",
                               parent=target)
        return False
    return True


def ask_choice(parent, title, text, options):
    """三选一弹框(如 仪表未连接: 离线继续 / 等仪表 / 取消)。
    options=[(按钮文字, 返回值)]; 返回所选返回值, 直接关闭窗口返回 None。
    注意: 弹框必须挂在调用它的窗口上(如自动化测试窗口), 否则会被那个窗口
    盖住看不到, 表现为"点了没反应"。"""
    root = _app_root(parent)
    try:
        owner = parent.winfo_toplevel() if hasattr(parent, "winfo_toplevel") else root
    except Exception:
        owner = root
    top = tk.Toplevel(owner)
    top.title(title)
    top.transient(owner)
    top.resizable(False, False)
    ttk.Label(top, text=text, justify="left",
              wraplength=560).pack(anchor="w", padx=16, pady=(14, 10))
    bar = ttk.Frame(top)
    bar.pack(fill="x", padx=12, pady=(0, 12))
    ans = {"v": None}

    def pick(v):
        ans["v"] = v
        top.destroy()

    for _text, _val in options:
        ttk.Button(bar, text=_text, command=lambda v=_val: pick(v)).pack(
            side="left", padx=4, ipadx=10, pady=2)
    top.protocol("WM_DELETE_WINDOW", top.destroy)
    top.update_idletasks()
    # 居中显示在调用它的窗口上, 并临时置顶, 保证不会被父窗口压住
    try:
        x = owner.winfo_rootx() + (owner.winfo_width() - top.winfo_width()) // 2
        y = owner.winfo_rooty() + (owner.winfo_height() - top.winfo_height()) // 3
        top.geometry(f"+{max(0, x)}+{max(0, y)}")
    except Exception:
        pass
    try:
        top.lift()
        top.attributes("-topmost", True)
        top.after(800, lambda: top.winfo_exists()
                  and top.attributes("-topmost", False))
    except Exception:
        pass
    top.grab_set()
    top.focus_force()
    owner.wait_window(top)
    return ans["v"]


# ---------------- 图表 ----------------
class ChartPanel(ttk.Frame):
    """拧紧曲线 —— 视觉完全复刻上位机「智能拧紧」RecordChart / DebugView:
      · 标题居中加粗: 扭矩/角度/速度曲线; 图例位于左上(空心圆标记);
      · 横轴 = 采样点序号, 范围随点数自动伸缩;
      · 三条曲线各一条纵轴: 扭矩(左,蓝 #5470C6) / 角度(右,金 #f6de87) /
        转速(右偏,绿 #91CC75), 彩色轴线与刻度;
      · 浅灰水平虚线网格, 空心圆数据点标记;
      · 红色虚线 = 本次目标扭矩; 可选贴合点粉色阴影;
      · 底部 dataZoom 滑块可缩放横轴; 鼠标移动显示十字光标 + 三曲线数值。
    auto_scale=True: 扭矩轴按本次数据自动缩放(自动测试页);
    auto_scale=False: 扭矩轴用 set_curve_ranges() 给定的程序量程(控制器页)。
    single=True: 仅主曲线; single=False: 主曲线下方另有"测量值趋势/线性度"子图。
    """
    COL_TORQUE = "#5470C6"
    COL_ANGLE = "#f6de87"
    COL_SPEED = "#91CC75"
    COL_GRID = "#c8c8c8"

    def __init__(self, parent, single=False, auto_scale=True):
        super().__init__(parent)
        import matplotlib
        matplotlib.use("TkAgg")
        matplotlib.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "Arial Unicode MS"]
        matplotlib.rcParams["axes.unicode_minus"] = False
        from matplotlib.figure import Figure
        from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
        self.fig = Figure(figsize=(7.0, 4.2), dpi=96, facecolor="#f5f5f5")
        self.single = single
        self.auto_scale = auto_scale
        from matplotlib.widgets import RangeSlider
        # 右侧放两条纵轴(角度/转速), 右边距留宽; 底部留 dataZoom 滑块位置
        if single:
            self.ax1 = self.fig.add_subplot(111)
            self.ax2 = None
            self.fig.subplots_adjust(left=0.09, right=0.70, top=0.90, bottom=0.16)
            sax = self.fig.add_axes([0.12, 0.05, 0.50, 0.028])
        else:
            # 主曲线占约 2.4/3.4 高度, 下方测量值趋势子图占 1/3.4
            gs = self.fig.add_gridspec(2, 1, height_ratios=(2.4, 1), hspace=0.55)
            self.ax1 = self.fig.add_subplot(gs[0])
            self.ax2 = self.fig.add_subplot(gs[1])
            self.fig.subplots_adjust(left=0.09, right=0.70, top=0.91, bottom=0.10)
            sax = self.fig.add_axes([0.12, 0.03, 0.50, 0.024])
        # 用固定请求尺寸的容器包住画布: 否则图表会不断把整页最小宽度撑大,
        # 导致右侧的按钮/日志被挤出窗口(容器关闭尺寸传递, 画布仍随容器缩放)
        self.plotbox = ttk.Frame(self, width=460, height=300)
        self.plotbox.pack(fill="both", expand=True)
        self.plotbox.pack_propagate(False)
        self.canvas = FigureCanvasTkAgg(self.fig, master=self.plotbox)
        self.canvas.get_tk_widget().pack(fill="both", expand=True)
        self._ax_ang = None
        self._ax_spd = None
        self._curve = {"torque": [], "angle": [], "speed": [],
                       "target": None, "fit": None}
        self._ranges = {"torque": None, "angle": None, "speed": None}
        self._redraw_pending = False
        self._user_zoomed = False
        self._syncing_slider = False
        self._cursor = None
        self._tip = None
        self._cursor_idx = None
        # dataZoom 滑块: 缩放横轴范围(复刻上位机底部滑块)
        self.slider = RangeSlider(sax, "", 0, 1, valinit=(0, 1))
        sax.tick_params(labelsize=7)
        self.slider.on_changed(self._on_slider)
        # 鼠标移动: 十字光标 + 三曲线数值提示
        self.canvas.mpl_connect("motion_notify_event", self._on_mouse_move)
        self.canvas.mpl_connect("axes_leave_event",
                                lambda e: self._hide_cursor())
        # 曲线选择: 默认三轴全显(与上位机一致), 也可只看其中一条
        sel = ttk.Frame(self)
        sel.pack(fill="x", padx=4, pady=(2, 0), before=self.plotbox)
        ttk.Label(sel, text="曲线显示:").pack(side="left")
        self.var_series = tk.StringVar(value="全部")
        self.cb_series = ttk.Combobox(sel, textvariable=self.var_series, width=9,
                                      state="readonly",
                                      values=("全部", "扭矩", "角度", "速度"))
        self.cb_series.pack(side="left", padx=4)
        self.cb_series.bind("<<ComboboxSelected>>", lambda e: self._redraw_curve())
        ttk.Label(sel, text="(拧松曲线不采集)", foreground="#888").pack(side="left", padx=6)
        self._reset()

    def _reset(self):
        self._curve = {"torque": [], "angle": [], "speed": [],
                       "target": None, "fit": None}
        self._user_zoomed = False
        self._redraw_curve()
        if self.ax2 is not None:
            self.ax2.clear()
            self.ax2.set_title("测量值趋势", fontsize=8)
            self.ax2.set_xlabel("序号", fontsize=7)
            self.ax2.set_ylabel("N·m", fontsize=7)
            self.ax2.tick_params(labelsize=7)
            self.ax2.grid(True, alpha=0.25)
        self.canvas.draw_idle()

    def _redraw_curve(self):
        """重绘拧紧曲线; 任何绘图异常都不能影响主程序消息处理"""
        try:
            self._redraw_curve_impl()
        except Exception as e:
            try:
                print("曲线重绘异常:", e)
            except Exception:
                pass

    def set_curve_ranges(self, torque=None, angle=None, speed=None):
        """按控制器程序中设定的最高扭矩/转速/角度固定纵坐标量程;
        传 None 表示该曲线仍按数据自动缩放。auto_scale=True 时扭矩轴忽略此值。"""
        self._ranges = {"torque": torque or None, "angle": angle or None,
                        "speed": speed or None}
        self._schedule_redraw()

    def _clear_extra_axes(self):
        for name in ("_ax_ang", "_ax_spd"):
            ax = getattr(self, name, None)
            if ax is not None:
                try:
                    ax.remove()
                except Exception:
                    pass
                setattr(self, name, None)

    def _redraw_curve_impl(self):
        ax = self.ax1
        ax.clear()
        self._clear_extra_axes()
        # 标题: 居中加粗, 复刻上位机(位于图表顶部)
        ax.set_title("扭矩/角度/速度曲线 (电批控制器估算扭矩)", fontsize=11,
                     fontweight="bold", color="#333333", pad=8)
        ax.set_facecolor("#ffffff")
        mode = self.var_series.get() if hasattr(self, "var_series") else "全部"
        tor = self._curve.get("torque") or []
        ang = self._curve.get("angle") or []
        spd = self._curve.get("speed") or []
        target = self._curve.get("target")
        fit = self._curve.get("fit")
        show_tor = mode in ("扭矩", "全部") and bool(tor)
        show_ang = mode in ("角度", "全部") and bool(ang)
        show_spd = mode in ("速度", "全部") and bool(spd)
        n = max(len(tor), len(ang), len(spd))
        # 横轴: 采样点序号, 随点数自适应; 空数据默认 0~500 整数刻度
        if n > 1:
            ax.set_xlim(0, n - 1)
        else:
            ax.set_xlim(0, 500)
        ax.set_xlabel("采样点", fontsize=8)
        if n == 0:
            ax.text(0.5, 0.5, "暂无曲线数据 (等待拧紧)", transform=ax.transAxes,
                    ha="center", va="center", fontsize=12, color="#999")
        # 水平虚线网格 (复刻上位机)
        ax.grid(True, axis="y", linestyle="--", linewidth=0.6,
                color=self.COL_GRID, alpha=0.55)
        ax.set_axisbelow(True)
        ax.tick_params(axis="x", labelsize=8)
        ax.spines["top"].set_visible(False)
        ax.spines["bottom"].set_color("#888")
        # 数据点较多时按比例抽样显示空心圆标记, 避免重叠
        me = max(1, n // 70) if n else 1
        handles = []
        # ---- 扭矩: 左轴 ----
        if show_tor:
            ln, = ax.plot(range(len(tor)), tor, color=self.COL_TORQUE,
                          linewidth=1.4, marker="o", markerfacecolor="white",
                          markeredgecolor=self.COL_TORQUE, markersize=3.2,
                          markeredgewidth=0.8, markevery=me, label="扭矩")
            handles.append(ln)
        ax.set_ylabel("扭矩", color=self.COL_TORQUE if show_tor else "#333",
                      fontsize=9, loc="top")
        ax.tick_params(axis="y", colors=self.COL_TORQUE if show_tor else "#333",
                       labelsize=8)
        ax.spines["left"].set_color(self.COL_TORQUE if show_tor else "#333")
        if self.auto_scale:
            top = max((max(tor) if tor else 0.0), float(target or 0.0)) or 1.0
            ax.set_ylim(0, top * 1.15)
        else:
            rng_tor = self._ranges.get("torque")
            if rng_tor:
                ax.set_ylim(0, float(rng_tor))
            elif tor:
                ax.set_ylim(0, (max(tor) or 1.0) * 1.15)
        # ---- 角度: 右轴 ----
        if show_ang:
            ax_ang = ax.twinx()
            ax_ang.plot(range(len(ang)), ang, color=self.COL_ANGLE,
                        linewidth=1.1, marker="o", markerfacecolor="white",
                        markeredgecolor=self.COL_ANGLE, markersize=3.0,
                        markeredgewidth=0.8, markevery=me, label="角度")
            ax_ang.set_ylabel("角度", color=self.COL_ANGLE, fontsize=9, loc="top")
            ax_ang.tick_params(axis="y", colors=self.COL_ANGLE, labelsize=8)
            ax_ang.spines["right"].set_color(self.COL_ANGLE)
            ax_ang.spines["top"].set_visible(False)
            handles.append(ax_ang.get_lines()[-1])
            self._ax_ang = ax_ang
        # ---- 转速: 右偏轴 ----
        if show_spd:
            ax_spd = ax.twinx()
            offset = 58 if show_ang else 0
            ax_spd.spines["right"].set_position(("outward", offset))
            ax_spd.plot(range(len(spd)), spd, color=self.COL_SPEED,
                        linewidth=1.1, marker="o", markerfacecolor="white",
                        markeredgecolor=self.COL_SPEED, markersize=3.0,
                        markeredgewidth=0.8, markevery=me, label="速度")
            ax_spd.set_ylabel("速度", color=self.COL_SPEED, fontsize=9, loc="top")
            ax_spd.tick_params(axis="y", colors=self.COL_SPEED, labelsize=8)
            ax_spd.spines["right"].set_color(self.COL_SPEED)
            ax_spd.spines["top"].set_visible(False)
            handles.append(ax_spd.get_lines()[-1])
            self._ax_spd = ax_spd
        # 贴合点: 粉色阴影区 + 虚线标记 (可选)
        if fit is not None and n > 1 and 0 <= fit < n:
            ax.axvspan(fit, n - 1, color="#ffadb1", alpha=0.22, zorder=0)
            ax.axvline(fit, color="#e05c6a", linestyle="--", linewidth=0.9)
        # 目标扭矩: 红色虚线
        if target:
            ax.axhline(float(target), color="#d93025", linestyle="--",
                       linewidth=1.0, label="目标")
        # 图例: 左上, 空心圆标记
        if handles:
            ax.legend(handles=handles, labels=[h.get_label() for h in handles],
                      loc="upper left", fontsize=8, framealpha=0.85,
                      edgecolor="#cccccc")
        # 同步 dataZoom 滑块与光标 (不打断用户已缩放的视图)
        self._sync_slider(n)
        self._rebuild_cursor()
        self.canvas.draw_idle()

    def _schedule_redraw(self):
        """实时曲线每 80ms 刷新一次, 合并成 ~8Hz 重绘, 避免界面卡顿"""
        if self._redraw_pending:
            return
        self._redraw_pending = True
        try:
            self.after(120, self._do_redraw)
        except Exception:
            self._do_redraw()

    def _do_redraw(self):
        self._redraw_pending = False
        try:
            self._redraw_curve()
        except Exception:
            pass

    def update_trace(self, values, target=None, angle=None, speed=None, fit=None):
        old_n = max(len(self._curve.get("torque") or []),
                    len(self._curve.get("angle") or []),
                    len(self._curve.get("speed") or []))
        new_n = max(len(values or []), len(angle or []), len(speed or []))
        if new_n != old_n:
            # 采样点数变化(实时采集增长)时重置缩放, 保证曲线始终完整显示,
            # 不被用户此前拖动 dataZoom 滑块留下的旧范围裁掉
            self._user_zoomed = False
        self._curve = {"torque": list(values or []),
                       "angle": list(angle or []),
                       "speed": list(speed or []),
                       "target": target,
                       "fit": fit}
        self._schedule_redraw()

    # ---- dataZoom 滑块 (复刻上位机底部横轴缩放条) ----
    def _sync_slider(self, n):
        try:
            mx = float(n - 1 if n > 1 else 500)
            # 滑块量程随采样点数更新, 否则 set_val 会被裁剪到初始量程 0~1
            self.slider.valmin = 0.0
            self.slider.valmax = mx
            try:
                self.slider.ax.set_xlim(0.0, mx)
            except Exception:
                pass
            lo, hi = self.slider.val
            # 程序设定滑块时不标记为"用户已缩放", 保持实时曲线自动跟随
            self._syncing_slider = True
            try:
                if not self._user_zoomed:
                    self.slider.set_val((0.0, mx))
                else:
                    new_lo = min(max(float(lo), 0.0), mx)
                    new_hi = min(max(float(hi), 0.0), mx)
                    if new_hi <= new_lo:
                        new_hi = min(new_lo + 1.0, mx)
                    self.slider.set_val((new_lo, new_hi))
            finally:
                self._syncing_slider = False
        except Exception:
            pass

    def _on_slider(self, val):
        try:
            lo, hi = val
            n = max(len(self._curve.get("torque") or []),
                    len(self._curve.get("angle") or []),
                    len(self._curve.get("speed") or []))
            mx = n - 1 if n > 1 else 500
            if lo < 0:
                lo = 0
            if hi > mx:
                hi = mx
            if hi <= lo:
                hi = lo + 1
            if not self._syncing_slider:
                self._user_zoomed = True
            self.ax1.set_xlim(lo, hi)
            self.canvas.draw_idle()
        except Exception:
            pass

    # ---- 鼠标十字光标 + 三曲线数值提示 ----
    def _rebuild_cursor(self):
        # 每次重绘后光标对象失效, 重建(若之前有显示则保留索引)
        self._cursor = None
        self._tip = None
        if self._cursor_idx is not None:
            self._draw_cursor(self._cursor_idx)

    def _hide_cursor(self):
        try:
            if self._cursor is not None:
                self._cursor.remove()
                self._cursor = None
            if self._tip is not None:
                self._tip.remove()
                self._tip = None
            self._cursor_idx = None
            self.canvas.draw_idle()
        except Exception:
            pass

    def _draw_cursor(self, idx):
        tor = self._curve.get("torque") or []
        ang = self._curve.get("angle") or []
        spd = self._curve.get("speed") or []
        if not (tor or ang or spd):
            return
        ax = self.ax1
        try:
            if self._cursor is not None:
                self._cursor.remove()
            if self._tip is not None:
                self._tip.remove()
        except Exception:
            pass
        self._cursor = ax.axvline(idx, color="#888", linestyle="--",
                                  linewidth=0.8, zorder=5)
        tv = tor[idx] if idx < len(tor) else None
        av = ang[idx] if idx < len(ang) else None
        sv = spd[idx] if idx < len(spd) else None
        lines = ["x: %d" % idx]
        if tv is not None:
            lines.append("扭矩: %.3f" % tv)
        if av is not None:
            lines.append("角度: %.1f" % av)
        if sv is not None:
            lines.append("速度: %.0f" % sv)
        txt = "\n".join(lines)
        # 提示框放在光标右侧, 超出右边界则放左侧
        xlim = ax.get_xlim()
        span = xlim[1] - xlim[0] or 1
        tx = idx + span * 0.012
        ha = "left"
        if idx > xlim[0] + span * 0.62:
            tx = idx - span * 0.012
            ha = "right"
        self._tip = ax.text(tx, 0.97, txt, transform=ax.get_xaxis_transform(),
                            ha=ha, va="top", fontsize=7.5,
                            bbox=dict(boxstyle="round,pad=0.3", fc="white",
                                      ec="#999", alpha=0.92), zorder=6)

    def _on_mouse_move(self, event):
        if event.inaxes is not self.ax1 or event.xdata is None:
            return
        tor = self._curve.get("torque") or []
        ang = self._curve.get("angle") or []
        spd = self._curve.get("speed") or []
        n = max(len(tor), len(ang), len(spd))
        if n <= 0:
            return
        idx = int(round(event.xdata))
        idx = max(0, min(idx, n - 1))
        self._cursor_idx = idx
        self._draw_cursor(idx)
        self.canvas.draw_idle()

    def update_samples(self, samples, target=None, tol_pct=5.0):
        ax = self.ax2
        if ax is None:
            return
        ax.clear()
        ax.set_title("测量值趋势 (仪表峰值)")
        ax.set_xlabel("序号")
        ax.set_ylabel("N·m")
        ax.grid(True, alpha=0.25)
        xs, ys, cs = [], [], []
        for i, s in enumerate(samples, start=1):
            v = s.get("meter_nm")
            if v is None:
                v = s.get("use_nm")
            if v is None:
                continue
            xs.append(i)
            ys.append(v)
            cs.append("#1a7f37" if s.get("judge") == "OK" else "#d93025")
        if xs:
            ax.scatter(xs, ys, c=cs, s=22, zorder=3)
            ax.plot(xs, ys, color="#888", linewidth=0.7, alpha=0.6)
        if target:
            ax.axhline(target, color="#0a66c2", linewidth=1.2)
            tol = target * tol_pct / 100.0
            ax.axhline(target + tol, color="#b45309", linestyle="--", linewidth=0.9)
            ax.axhline(target - tol, color="#b45309", linestyle="--", linewidth=0.9)
        self.canvas.draw_idle()

    def update_linearity(self, points, fit):
        ax = self.ax2
        if ax is None:
            return
        ax.clear()
        ax.set_title("线性度: 实测均值 vs 目标")
        ax.set_xlabel("目标 N·m")
        ax.set_ylabel("实测均值 N·m")
        ax.grid(True, alpha=0.25)
        if points:
            ax.scatter([p[0] for p in points], [p[1] for p in points],
                       color="#d93025", s=28, zorder=3)
            lo = min(p[0] for p in points)
            hi = max(p[0] for p in points)
            if fit:
                ax.plot([lo, hi], [fit["slope"] * lo + fit["intercept"],
                                   fit["slope"] * hi + fit["intercept"]],
                        color="#0a66c2", linewidth=1.4)
            ax.plot([lo, hi], [lo, hi], color="#999", linestyle=":", linewidth=1)
        self.canvas.draw_idle()


class ScrollFrame(ttk.Frame):
    """带竖向滚动条的容器: 内容放在 .body 里。
    用于参数区太高时仍能看到下方的曲线(内容超出时可滚动)。"""

    def __init__(self, parent, height=220):
        super().__init__(parent)
        self.canvas = tk.Canvas(self, highlightthickness=0, height=height, bd=0)
        self.vsb = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.hsb = ttk.Scrollbar(self, orient="horizontal", command=self.canvas.xview)
        self.canvas.configure(yscrollcommand=self.vsb.set,
                              xscrollcommand=self._on_xscroll)
        self.vsb.pack(side="right", fill="y")
        self.hsb.pack(side="bottom", fill="x")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.body = ttk.Frame(self.canvas)
        self._win = self.canvas.create_window((0, 0), window=self.body, anchor="nw")
        self.body.bind("<Configure>", self._on_body)
        self.canvas.bind("<Configure>", self._on_canvas)

    def bind_wheel_tree(self):
        """给内容区所有控件绑定滚轮: 鼠标停在任意输入框上也能滚动参数区"""
        def walk(w):
            try:
                w.bind("<MouseWheel>", self._on_wheel)
                w.bind("<Shift-MouseWheel>", self._on_wheel_x)
            except Exception:
                pass
            for c in w.winfo_children():
                walk(c)
        walk(self.body)

    def _on_wheel_x(self, e):
        try:
            self.canvas.xview_scroll(int(-1 * (e.delta / 120)), "units")
        except Exception:
            pass

    def _on_xscroll(self, first, last):
        # 内容不超出可视宽度时隐藏水平滚动条, 超出时才显示
        self.hsb.set(first, last)
        try:
            need = not (float(first) <= 0.0 and float(last) >= 1.0)
            if need and not self.hsb.winfo_ismapped():
                self.hsb.pack(side="bottom", fill="x", before=self.canvas)
            elif not need and self.hsb.winfo_ismapped():
                self.hsb.pack_forget()
        except Exception:
            pass

    def _fit(self):
        """同步 body 宽度 = max(canvas可视宽, 内容固有宽), 并更新滚动区。
        同时让 canvas 自身请求内容宽度, 使外层列按内容尺寸排布(右侧不留空白)。"""
        try:
            need_w = max(self.body.winfo_reqwidth(), 1)
            if self.canvas.winfo_reqwidth() != need_w:
                self.canvas.configure(width=need_w)
            w = max(self.canvas.winfo_width(), need_w)
            cur = float(self.canvas.itemcget(self._win, "width") or 0)
            if abs(cur - w) > 1:
                self.canvas.itemconfigure(self._win, width=w)
            self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        except Exception:
            pass

    def _on_body(self, _e=None):
        self._fit()

    def _on_canvas(self, _e=None):
        self._fit()

    def _on_wheel(self, e):
        try:
            if self.body.winfo_reqheight() <= self.canvas.winfo_height():
                return
            self.canvas.yview_scroll(int(-1 * (e.delta / 120)), "units")
        except Exception:
            pass


# ---------------- 电批控制器 ----------------
class ControllerTab(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent)
        self.app = app
        self._tcp_widgets = []
        self._rtu_widgets = []
        self._build()

    def _build(self):
        # 左列按内容宽度排布(不多占空白), 右侧曲线占满剩余空间
        self.columnconfigure(0, weight=0)
        self.columnconfigure(1, weight=1, minsize=430)
        self.rowconfigure(0, weight=1)
        scroll = ScrollFrame(self)
        scroll.grid(row=0, column=0, sticky="nsew", padx=(6, 2), pady=(4, 6))
        host = scroll.body
        conn = ttk.LabelFrame(host, text="ATF6000 连接 (网口TCP / 485RTU)  —  通讯地址在「设置 → 设备通讯地址」修改")
        conn.pack(fill="x", padx=2, pady=6)
        self.var_proto = tk.StringVar(value="TCP")
        ttk.Label(conn, text="通讯方式:").grid(row=0, column=0, sticky="e", padx=4, pady=3)
        cb = ttk.Combobox(conn, textvariable=self.var_proto, values=("TCP", "RTU"),
                          width=7, state="disabled")
        cb.grid(row=0, column=1, padx=3, pady=3)
        cb.bind("<<ComboboxSelected>>", lambda e: self._proto_changed())

        self.var_ip = tk.StringVar(value="192.168.1.123")
        self.var_port = tk.StringVar(value="502")
        self.var_slave = tk.StringVar(value="1")
        ttk.Label(conn, text="IP:").grid(row=0, column=2, sticky="e", padx=4)
        w = ttk.Entry(conn, textvariable=self.var_ip, width=13, state="readonly")
        w.grid(row=0, column=3, padx=3)
        self._tcp_widgets.append(w)
        ttk.Label(conn, text="端口:").grid(row=0, column=4, sticky="e", padx=4)
        w = ttk.Entry(conn, textvariable=self.var_port, width=6, state="readonly")
        w.grid(row=0, column=5, padx=3)
        self._tcp_widgets.append(w)
        # 每行控件不超过 6 列, 避免整行过宽被右边界裁剪
        ttk.Label(conn, text="站号:").grid(row=0, column=6, sticky="e", padx=4)
        w = ttk.Entry(conn, textvariable=self.var_slave, width=5, state="readonly")
        w.grid(row=0, column=7, padx=3)
        self._tcp_widgets.append(w)

        self.var_com = tk.StringVar(value=self._default_port())
        self.var_baud = tk.StringVar(value="115200")
        self.var_parity = tk.StringVar(value="N")
        self.var_stop = tk.StringVar(value="1")
        ttk.Label(conn, text="COM:").grid(row=1, column=0, sticky="e", padx=4, pady=3)
        self.cb_com = ttk.Combobox(conn, textvariable=self.var_com, width=8,
                                   values=self._port_values(), state="disabled")
        self.cb_com.grid(row=1, column=1, padx=3)
        self.cb_com.bind("<Button-1>", lambda e: self._refresh_ports())
        self._rtu_widgets.append(self.cb_com)
        ttk.Label(conn, text="波特率:").grid(row=1, column=2, sticky="e", padx=4)
        w = ttk.Combobox(conn, textvariable=self.var_baud, width=7, state="disabled",
                         values=("9600", "19200", "38400", "57600", "115200"))
        w.grid(row=1, column=3, padx=3)
        self._rtu_widgets.append(w)
        ttk.Label(conn, text="校验:").grid(row=1, column=4, sticky="e", padx=4)
        w = ttk.Combobox(conn, textvariable=self.var_parity, width=4, state="disabled",
                         values=("N", "E", "O"))
        w.grid(row=1, column=5, padx=3)
        self._rtu_widgets.append(w)
        ttk.Label(conn, text="停止位:").grid(row=1, column=6, sticky="e", padx=4)
        w = ttk.Combobox(conn, textvariable=self.var_stop, width=4, values=("1", "2"),
                         state="disabled")
        w.grid(row=1, column=7, padx=3)
        self._rtu_widgets.append(w)

        bar = ttk.Frame(conn)
        bar.grid(row=2, column=0, columnspan=2, padx=4, sticky="w")
        self.btn_conn = _btn(bar, "连接控制器", self._connect)
        self.btn_conn.pack(side="left", padx=2)
        _btn(bar, "断开", self._disconnect).pack(side="left", padx=2)

        self.var_state = tk.StringVar(value="未连接")
        self.var_unit = tk.StringVar(value="单位: -")
        ttk.Label(conn, textvariable=self.var_state, foreground="#1a7f37",
                  font=("Microsoft YaHei", 10, "bold")).grid(
            row=2, column=2, columnspan=2, sticky="w", padx=6, pady=2)
        ttk.Label(conn, textvariable=self.var_unit, foreground="#555").grid(
            row=2, column=4, columnspan=4, sticky="w", padx=6, pady=2)
        self.var_model_name = tk.StringVar(value="电批型号: -")
        ttk.Label(conn, textvariable=self.var_model_name, foreground="#0a66c2",
                  font=("Microsoft YaHei", 10, "bold")).grid(
            row=3, column=0, columnspan=4, sticky="w", padx=6, pady=2)
        self.var_model_code = tk.StringVar(value="型号编号: -")
        ttk.Label(conn, textvariable=self.var_model_code, foreground="#555").grid(
            row=3, column=4, columnspan=4, sticky="w", padx=6, pady=2)
        ttk.Label(host, text="提示: 控制器与扭矩仪需同时通讯联动时, 控制器请使用网口(TCP); "
                             "USB-485 与仪表 USB 同时使用可能冲突",
                  foreground="#b45309", wraplength=720, justify="left").pack(
            fill="x", padx=8, pady=2)

        status = ttk.LabelFrame(host, text="实时状态")
        status.pack(fill="x", padx=2, pady=4)
        self.var_st = tk.StringVar(value="-")
        self.var_tq = tk.StringVar(value="-")
        self.var_sp = tk.StringVar(value="-")
        self.var_ag = tk.StringVar(value="-")
        self.var_pg = tk.StringVar(value="-")
        self.var_al = tk.StringVar(value="-")
        self.var_volt = tk.StringVar(value="-")
        self.var_temp = tk.StringVar(value="-")
        items = [("状态", self.var_st), ("实时扭矩(N.m)", self.var_tq), ("转速", self.var_sp),
                 ("角度", self.var_ag), ("程序号", self.var_pg), ("告警码", self.var_al),
                 ("电压(V)", self.var_volt), ("温度(℃)", self.var_temp)]
        for i, (k, v) in enumerate(items):
            r, c = divmod(i, 4)
            ttk.Label(status, text=k + ":").grid(row=r, column=c * 2, sticky="e",
                                                 padx=4, pady=4)
            ttk.Label(status, textvariable=v, font=("Consolas", 12, "bold"),
                      foreground="#0a66c2").grid(row=r, column=c * 2 + 1, sticky="w", padx=4)

        keys = ttk.LabelFrame(host, text="启动/方向按键键值 与 门槛值")
        keys.pack(fill="x", padx=2, pady=4)
        self.var_key_start_val = tk.StringVar(value="—")
        self.var_key_dir_val = tk.StringVar(value="—")
        ttk.Label(keys, text="启动键值:").grid(row=0, column=0, sticky="e", padx=4, pady=3)
        ttk.Label(keys, textvariable=self.var_key_start_val, font=("Consolas", 13, "bold"),
                  foreground="#0a66c2").grid(row=0, column=1, sticky="w", padx=4)
        ttk.Label(keys, text="方向键值:").grid(row=0, column=2, sticky="e", padx=4)
        ttk.Label(keys, textvariable=self.var_key_dir_val, font=("Consolas", 13, "bold"),
                  foreground="#0a66c2").grid(row=0, column=3, sticky="w", padx=4)
        self.var_key_start_th = tk.StringVar()
        self.var_key_dir_th = tk.StringVar()
        ttk.Label(keys, text="启动门槛:").grid(row=0, column=4, sticky="e", padx=3)
        self.ent_key_start_th = ttk.Entry(keys, textvariable=self.var_key_start_th, width=6)
        self.ent_key_start_th.grid(row=0, column=5, padx=2)
        ttk.Label(keys, text="方向门槛:").grid(row=0, column=6, sticky="e", padx=3)
        self.ent_key_dir_th = ttk.Entry(keys, textvariable=self.var_key_dir_th, width=6)
        self.ent_key_dir_th.grid(row=0, column=7, padx=2)
        # 按钮与键值显示排在同一行
        _btn(keys, "读取键值",
             lambda: self.app.engine.send("read_keys", True)).grid(
            row=0, column=8, padx=3)
        _btn(keys, "写入阈值", self._write_key_th).grid(row=0, column=9, padx=3)

        cfg_keys = getattr(self.app, "cfg", {}) or {}
        self.var_kr = {}
        for k, _addr in (("sv", 1292), ("dv", 1293), ("st", 89), ("dt", 90)):
            v = cfg_keys.get("key_reg_" + k, _addr)
            self.var_kr[k] = tk.StringVar(value="" if v in (None, "") else str(v))
        ttk.Label(keys, text="连接后自动读取; 阈值写入前会弹窗确认",
                  foreground="#888").grid(row=1, column=0, columnspan=10,
                                          sticky="w", padx=6, pady=(0, 4))

        self._current_mode = 1
        self._mode_syncing = False
        self._mode_hold_until = 0.0
        ttk.Label(status, text="电批控制:").grid(row=2, column=0, sticky="e",
                                                 padx=4, pady=4)
        self.var_mode = tk.StringVar(value=START_MODE_TEXT[1])
        self.cb_mode = ttk.Combobox(status, textvariable=self.var_mode, width=15,
                                    state="readonly",
                                    values=[t for t, _ in START_MODES])
        self.cb_mode.grid(row=2, column=1, sticky="w", padx=4)
        self.cb_mode.bind("<<ComboboxSelected>>", lambda e: self._apply_start_mode())
        self.var_mode_hint = tk.StringVar(value="")
        ttk.Label(status, textvariable=self.var_mode_hint, foreground="#b45309").grid(
            row=2, column=2, columnspan=6, sticky="w", padx=4)

        ttk.Label(status, text="仪表实测:").grid(row=3, column=0, sticky="e",
                                                 padx=4, pady=4)
        self.var_meter = tk.StringVar(value="—")
        ttk.Label(status, textvariable=self.var_meter, font=("Consolas", 13, "bold"),
                  foreground="#1a7f37").grid(row=3, column=1, sticky="w", padx=4)
        ttk.Label(status, text="仪表峰值:").grid(row=3, column=2, sticky="e", padx=4)
        self.var_meter_pk = tk.StringVar(value="—")
        ttk.Label(status, textvariable=self.var_meter_pk, font=("Consolas", 13, "bold"),
                  foreground="#1a7f37").grid(row=3, column=3, sticky="w", padx=4)
        self.var_meter_unit = tk.StringVar(value="单位: -")
        ttk.Label(status, textvariable=self.var_meter_unit, foreground="#555").grid(
            row=3, column=4, columnspan=2, sticky="w", padx=4)

        manual = ttk.LabelFrame(host, text="手动控制 / 校准系数")
        manual.pack(fill="x", padx=2, pady=4)
        self.var_prog = tk.StringVar(value="0")
        ttk.Label(manual, text="程序号:").grid(row=0, column=0, sticky="e", padx=4, pady=3)
        ttk.Entry(manual, textvariable=self.var_prog, width=5).grid(row=0, column=1, padx=3)
        # 手动操作与工具按钮排在同一行, 利用容器右侧空间。
        # 用经典按钮控件: 宽度自适应文字, 不像 vista 主题按钮那样有 113px 最小宽,
        # 7 个按钮才能排进一行而不被裁剪。
        self.btn_cw = _btn(manual, "正转")
        self.btn_cw.grid(row=0, column=2, padx=3)
        self.btn_cw.bind("<ButtonPress-1>", lambda e: self._jog(0))
        self.btn_cw.bind("<ButtonRelease-1>", lambda e: self._jog_stop())
        self.btn_ccw = _btn(manual, "反转")
        self.btn_ccw.grid(row=0, column=3, padx=3)
        self.btn_ccw.bind("<ButtonPress-1>", lambda e: self._jog(1))
        self.btn_ccw.bind("<ButtonRelease-1>", lambda e: self._jog_stop())
        _btn(manual, "停止", self._stop).grid(row=0, column=4, padx=3)
        _btn(manual, "告警复位",
             lambda: self.app.engine.send("clear_alarm")).grid(
            row=0, column=5, padx=3)
        _btn(manual, "校准时间", self._sync_time).grid(row=0, column=6, padx=3)
        _btn(manual, "读记录",
             lambda: self.app.engine.send("read_record")).grid(
            row=0, column=7, padx=3)
        self.btn_factory = _btn(manual, "恢复出厂", self._factory_reset)
        self.btn_factory.grid(row=0, column=8, padx=3)
        self.var_factory = tk.StringVar(value="恢复出厂: 待机")
        ttk.Label(manual, textvariable=self.var_factory, foreground="#b45309").grid(
            row=1, column=0, columnspan=3, sticky="w", padx=6)
        self.var_time = tk.StringVar(value="控制器时间: -")
        ttk.Label(manual, textvariable=self.var_time, foreground="#555").grid(
            row=1, column=3, columnspan=6, sticky="w", padx=4)

        self.var_kp = tk.StringVar(value="-")
        self.var_b = tk.StringVar(value="-")
        ttk.Label(manual, text="Kp(%):").grid(row=2, column=0, sticky="e", padx=4, pady=3)
        ttk.Entry(manual, textvariable=self.var_kp, width=6).grid(row=2, column=1, padx=3)
        ttk.Label(manual, text="Kb(修正截距):").grid(row=2, column=2, sticky="e", padx=4)
        ttk.Entry(manual, textvariable=self.var_b, width=6).grid(row=2, column=3, padx=3)
        _btn(manual, "读取系数",
             lambda: self.app.engine.send("read_factor")).grid(
            row=2, column=4, padx=3)
        _btn(manual, "写入系数", self._write_factor).grid(row=2, column=5, padx=3)
        self.var_rec = tk.StringVar(value="最新记录: -")
        ttk.Label(manual, textvariable=self.var_rec, foreground="#555").grid(
            row=3, column=0, columnspan=9, sticky="w", padx=6, pady=2)
        ttk.Label(manual, text="正转/反转按住不放即连续转动", foreground="#888").grid(
            row=4, column=0, columnspan=9, sticky="w", padx=6)

        timed = ttk.LabelFrame(
            host, text="定时自动测试 (快速调试, 不等锁附OK)")
        timed.pack(fill="x", padx=2, pady=4)
        ttk.Label(timed, text="正转(s):").grid(row=0, column=0, sticky="e", padx=3, pady=3)
        self.var_fwd_time = tk.StringVar(value="3")
        self.ent_fwd = ttk.Entry(timed, textvariable=self.var_fwd_time, width=5)
        self.ent_fwd.grid(row=0, column=1, padx=2)
        ttk.Label(timed, text="拧松(s):").grid(row=0, column=2, sticky="e", padx=3)
        self.var_rev_time = tk.StringVar(value="2")
        self.ent_rev = ttk.Entry(timed, textvariable=self.var_rev_time, width=5)
        self.ent_rev.grid(row=0, column=3, padx=2)
        # 模式选择紧跟时间参数, 同一行排布, 充分利用容器宽度
        self.var_timed_mode = tk.StringVar(value="count")
        self.rb_count = tk.Radiobutton(timed, text="按次数", value="count",
                                       variable=self.var_timed_mode, font=_BTN_FONT,
                                       command=self._timed_mode_changed)
        self.rb_count.grid(row=0, column=4, padx=3)
        self.var_cycles = tk.StringVar(value="10")
        self.ent_cycles = ttk.Entry(timed, textvariable=self.var_cycles, width=5)
        self.ent_cycles.grid(row=0, column=5, padx=2)
        ttk.Label(timed, text="次").grid(row=0, column=6, sticky="w")
        self.rb_time = tk.Radiobutton(timed, text="按时间", value="time",
                                      variable=self.var_timed_mode, font=_BTN_FONT,
                                      command=self._timed_mode_changed)
        self.rb_time.grid(row=0, column=7, padx=3)
        self.var_duration = tk.StringVar(value="5")
        self.cb_duration = ttk.Combobox(timed, textvariable=self.var_duration, width=5,
                                        state="disabled",
                                        values=("0.5", "1", "2", "3", "5", "10",
                                                "15", "20", "30", "60"))
        self.cb_duration.grid(row=0, column=8, padx=2)
        ttk.Label(timed, text="分").grid(row=0, column=9, sticky="w")
        self.btn_timed = _btn(timed, "自动测试", self._timed_start)
        self.btn_timed.grid(row=0, column=10, padx=4)
        self.btn_timed_stop = _btn(timed, "停止", self._timed_stop, state="disabled")
        self.btn_timed_stop.grid(row=0, column=11, padx=3)
        self.var_timed = tk.StringVar(value="定时测试: 待机")
        ttk.Label(timed, textvariable=self.var_timed, foreground="#b45309",
                  font=("Microsoft YaHei", 9, "bold")).grid(
            row=1, column=0, columnspan=12, sticky="w", padx=6, pady=2)
        self.var_timed_src = tk.StringVar(value="参数来源: -")
        ttk.Label(timed, textvariable=self.var_timed_src, foreground="#1565c0").grid(
            row=2, column=0, columnspan=12, sticky="w", padx=6, pady=(0, 2))
        self._timed_mode_changed()
        self._load_timed_from_station()

        right = ttk.Frame(self)
        right.grid(row=0, column=1, sticky="nsew", padx=(2, 6), pady=(4, 6))
        right.columnconfigure(0, weight=1)
        right.rowconfigure(0, weight=1)
        chartf = ttk.LabelFrame(right, text="实时拧紧曲线 (扭矩/角度/速度, 均取自电批控制器)")
        chartf.grid(row=0, column=0, sticky="nsew")
        self.chart = ChartPanel(chartf, single=True)
        self.chart.pack(fill="both", expand=True, padx=2, pady=2)
        self._proto_changed()
        self._load_conn_from_station()
        scroll.bind_wheel_tree()

    # ---- 2.0 多工位: 控制器通讯参数属于工位(设备层), 站台只管测试参数 ----
    def _load_conn_from_station(self):
        """从当前工位读取控制器通讯参数(每台控制器可不同 IP / COM)"""
        st = getattr(self.app, "position", None) or getattr(self.app, "station", None)
        if not isinstance(st, dict) or not st:
            return
        self.var_proto.set("RTU" if st.get("protocol") == "RTU" else "TCP")
        self.var_ip.set(str(st.get("ip") or "192.168.1.123"))
        self.var_port.set(str(st.get("port") or 502))
        self.var_slave.set(str(st.get("slave") or 1))
        if st.get("com"):
            self.var_com.set(str(st["com"]))
        self.var_baud.set(str(st.get("baud") or 115200))
        self.var_parity.set(str(st.get("parity") or "N"))
        self.var_stop.set(str(st.get("stopbits") or 1))
        self._proto_changed()

    def _save_conn_to_station(self, cfg):
        """把本页连接参数写回当前工位并保存, 下次打开自动带出"""
        st = getattr(self.app, "position", None)
        if not isinstance(st, dict) or not st:
            st = getattr(self.app, "station", None)
        if not isinstance(st, dict) or not st:
            return
        st.update({"protocol": cfg.get("protocol"), "ip": cfg.get("ip"),
                   "port": cfg.get("port"), "slave": cfg.get("slave"),
                   "com": cfg.get("com"), "baud": cfg.get("baud"),
                   "parity": cfg.get("parity"), "stopbits": cfg.get("stopbits"),
                   # 配过一次之后, 2.0 下次启动按这些参数自动连接
                   "ctrl_configured": True})
        try:
            self.app.save_station()
        except Exception:
            pass

    def _port_values(self):
        try:
            from serial.tools import list_ports
            ports = [p.device for p in list_ports.comports()]
        except Exception:
            ports = []
        return ports

    def _default_port(self):
        """默认控制器串口: 优先选排除扭矩仪后的剩余串口, 不支持自动扫描"""
        try:
            meter = str(getattr(getattr(self.app, "worker", None), "cfg", {}).get("port", ""))
        except Exception:
            meter = ""
        ports = self._port_values()
        others = [p for p in ports if p.upper() != meter.upper()]
        if len(others) == 1:
            return others[0]
        return ports[0] if ports else ""

    def _refresh_ports(self):
        self.cb_com.configure(values=self._port_values())

    def on_ctrl_port(self, port):
        if port:
            self.var_com.set(port)

    def _proto_changed(self):
        """通讯地址统一在设置页配置, 这里只按协议显示对应一组(全部只读)"""
        rtu = self.var_proto.get() == "RTU"
        for w in self._tcp_widgets:
            try:
                w.configure(state="readonly" if not rtu else "disabled")
            except Exception:
                w.configure(state="disabled")
        for w in self._rtu_widgets:
            w.configure(state="disabled")

    def _conn_cfg(self):
        return {
            "protocol": self.var_proto.get(),
            "ip": self.var_ip.get().strip(),
            "port": _i(self.var_port, 502),
            "slave": _i(self.var_slave, 1),
            "com": self.var_com.get().strip(),
            "baud": _i(self.var_baud, 115200),
            "parity": self.var_parity.get(),
            "stopbits": _i(self.var_stop, 1),
            "timeout": 1.2,
        }

    def _connect(self):
        # 已连接时重复点击只重新读取型号/参数, 不关闭 socket 重建连接;
        # 部分控制器释放旧连接较慢, 立即重连会被拒绝, 只能断电恢复。
        if getattr(self.app.engine, "connected", False):
            self.var_state.set("已连接")
            self.app.engine.send("read_system_info")
            self.app._append_log("控制器已连接, 已重新读取电批型号")
            return
        if self.var_proto.get() == "TCP" and not self.var_ip.get().strip():
            messagebox.showwarning("提示", "请填写控制器 IP")
            return
        if self.var_proto.get() == "RTU" and not self.var_com.get().strip():
            messagebox.showwarning("提示", "请选择控制器串口")
            return
        self.var_state.set("连接中…")
        cfg = self._conn_cfg()
        # 同一控制器只能被一个工位连接, 避免两个工位互相抢通讯
        try:
            owner = self.app.host.ctrl_addr_owner(
                self.app.position.get("id"), cfg)
        except Exception:
            owner = None
        if owner:
            self.var_state.set("未连接")
            messagebox.showwarning(
                "控制器已被占用",
                f"该控制器地址正在被工位「{owner}」连接。\n\n"
                "同一台控制器只能由一个工位连接，请先在那个工位断开。")
            return
        self._save_conn_to_station(cfg)
        self.app.engine.send("connect", cfg)

    def _disconnect(self):
        self.app.engine.send("disconnect")

    def _jog(self, direction):
        """按住启动 (正转/反转), 松开停止"""
        self.app.engine.send("manual_start", _i(self.var_prog, 0), int(direction))

    def _jog_stop(self):
        self.app.engine.send("manual_stop")

    def _stop(self):
        self.app.engine.send("manual_stop")

    def _sync_time(self):
        self.app.engine.send("set_time")

    def _write_factor(self):
        kp_raw = int(round(_f(self.var_kp, 100.0) * 10.0))
        b_raw = int(round(_f(self.var_b, 0.0) * 1000.0))
        self.app.engine.send("write_factor", kp_raw, b_raw)

    # ---- 定时自动测试 ----
    def _timed_mode_changed(self):
        by_time = self.var_timed_mode.get() == "time"
        self.ent_cycles.configure(state="disabled" if by_time else "normal")
        self.cb_duration.configure(state="normal" if by_time else "disabled")

    def _timed_lock(self, locked):
        """自动测试运行期间只锁定启停按钮; 参数由站台设置决定, 始终只读"""
        self.btn_timed.configure(state="disabled" if locked else "normal")
        self.btn_timed_stop.configure(state="normal" if locked else "disabled")

    # ---- 快速调试参数来自站台设置 (与自动测试页不互通) ----
    def _resolve_station(self):
        """按当前连接电批的型号匹配站台; 匹配不到则取第一个站台"""
        data = getattr(self.app, "station_data", None)
        if not data:
            return None
        stations = data.get("stations") or []
        if not stations:
            return None
        names = getattr(self, "_last_model_names", None) or []
        if names:
            hits = [s for s in stations if s.get("model") in names]
            if hits:
                return hits[0]
        return stations[0]

    def refresh_stations(self):
        self._load_timed_from_station()

    def _load_timed_from_station(self):
        """从站台读取快速调试参数作为默认值(可在本页临时修改, 不回写站台)"""
        s = self._resolve_station()
        if s:
            self.var_fwd_time.set(f"{float(s.get('timed_fwd_s') or 3):g}")
            self.var_rev_time.set(f"{float(s.get('timed_rev_s') or 2):g}")
            self.var_cycles.set(f"{int(s.get('timed_cycles') or 10)}")
            self.var_timed_mode.set(s.get("timed_mode") or "count")
            self.var_duration.set(f"{float(s.get('timed_duration_min') or 5):g}")
            self.var_timed_src.set(
                f"默认值来自站台「{s.get('name', '')}」, 可在本页临时修改; "
                f"与自动测试页不互通")
        else:
            self.var_timed_src.set("默认值: 未找到站台, 可直接在本页填写")
        # 参数可在本页调整(只影响本页快速调试, 不写回站台)
        for w in (self.ent_fwd, self.ent_rev,
                  self.rb_count, self.rb_time):
            w.configure(state="normal")
        self._timed_mode_changed()

    def _timed_start(self):
        if not self.app.engine.connected:
            messagebox.showwarning("提示", "请先连接控制器")
            return
        fwd = _f(self.var_fwd_time, 0.0)
        rev = _f(self.var_rev_time, 0.0)
        if fwd <= 0 or rev <= 0:
            messagebox.showwarning("提示", "正转时间和拧松时间必须大于 0")
            return
        program = _i(self.var_prog, 0)
        if program < 0 or program > 15:
            messagebox.showwarning("提示", "程序号只能是 0~15")
            return
        by_time = self.var_timed_mode.get() == "time"
        cycles = 1
        duration_s = 0.0
        if by_time:
            minutes = _f(self.var_duration, 0.0)
            if minutes <= 0:
                messagebox.showwarning("提示", "循环时间必须大于 0")
                return
            duration_s = minutes * 60.0
            mode_text = f"按时间 {minutes:g} 分钟"
        else:
            cycles = _i(self.var_cycles, 0)
            if cycles < 1:
                messagebox.showwarning("提示", "循环次数至少为 1")
                return
            mode_text = f"按次数 {cycles} 次"
        self.app.engine.send("timed_start", {
            "program": program, "forward_s": fwd, "reverse_s": rev,
            "cycles": cycles, "duration_s": duration_s})
        self._timed_lock(True)
        self.var_timed.set("定时测试: 启动中…")
        self.app._append_log(
            f"定时自动测试: 程序{program} 正转{fwd:g}s / 拧松{rev:g}s / {mode_text}")

    def _timed_stop(self):
        self.app.engine.send("timed_stop")
        self.var_timed.set("定时测试: 正在停止…")

    def on_timed_started(self, cfg):
        if not cfg:
            return
        self._timed_lock(True)
        duration_s = float(cfg.get("duration_s", 0) or 0)
        if duration_s > 0:
            mode_text = f"按时间 {duration_s / 60.0:g} 分钟"
        else:
            mode_text = f"按次数 {int(cfg.get('cycles', 0) or 0)} 次"
        self.var_timed.set(
            f"定时测试: 正转 {float(cfg.get('forward_s', 0)):g}s / "
            f"拧松 {float(cfg.get('reverse_s', 0)):g}s / {mode_text} 启动")

    def on_timed_progress(self, data):
        if not data:
            return
        cycles = int(data.get("cycles") or 0)
        if cycles > 0:
            text = f"第 {data.get('cycle')}/{cycles} 次"
        else:
            text = (f"第 {data.get('cycle')} 次 · 已用 "
                    f"{float(data.get('elapsed', 0) or 0):g}s / "
                    f"{float(data.get('duration_s', 0) or 0):g}s")
        self.var_timed.set(f"定时测试: {text} · {data.get('phase', '')}")

    def on_timed_done(self, data):
        cycles = (data or {}).get("cycles", 0)
        self.var_timed.set(f"定时测试: 已完成 {cycles} 次")
        self._timed_lock(False)

    def on_timed_stopped(self, data):
        self.var_timed.set("定时测试: 已停止")
        self._timed_lock(False)

    def on_timed_error(self, data):
        self.var_timed.set("定时测试异常: " + str((data or {}).get("message", "")))
        self._timed_lock(False)

    # 由 App 转发
    def on_state(self, text):
        self.var_state.set(text)
        if "已连接" in str(text):
            self._push_key_regs()

    def _push_key_regs(self):
        try:
            self.app.engine.send("set_key_regs", self._key_regs())
        except Exception:
            pass

    def on_sys_info(self, info):
        """控制器系统参数: 型号编号 -> 型号库匹配, 显示当前电批型号"""
        info = info or {}
        mt = info.get("model_type")
        if mt is None:
            return
        self._last_model_code = int(mt)
        self.var_model_code.set(f"型号编号: {mt}")
        data = getattr(self.app, "station_data", None)
        if data is None:
            self.var_model_name.set("电批型号: (型号库未加载)")
            return
        try:
            models = station_store.find_models_by_code(data, mt)
        except Exception:
            models = []
        self._last_model_names = [m["name"] for m in models]
        if models:
            self.var_model_name.set("电批型号: " + " / ".join(self._last_model_names))
        else:
            self.var_model_name.set(f"电批型号: 未匹配(编号 {mt})")
            self.app._append_log(f"控制器型号编号 {mt} 未匹配到型号库型号")
        # 型号变化后, 快速调试参数可能需切换到对应站台
        self._load_timed_from_station()
        # Cmk 页「手动拧紧」后的启动方式跟随电批编号自动更新
        try:
            self.app._cmk_update_manual_label()
        except Exception:
            pass
        # 识别到型号后自动取方案库里同型号的方案(新工位无需手工添加方案)
        try:
            self.app.auto_match_station()
        except Exception:
            pass

    def refresh_model_match(self):
        """型号库更新后重新匹配当前电批编号(不用断电/重连控制器)"""
        code = getattr(self, "_last_model_code", None)
        if code is not None:
            self.on_sys_info({"model_type": code})

    def on_status(self, st):
        if not st:
            return
        self.var_st.set(st.get("state_text", "-"))
        self.var_tq.set(f"{st.get('torque_nm', 0):.4f}")
        self.var_sp.set(str(st.get("speed", "-")))
        self.var_ag.set(str(st.get("angle", "-")))
        self.var_pg.set(str(st.get("program", "-")))
        self.var_al.set(str(st.get("alarm", "-")))
        self.var_volt.set(str(st.get("voltage", "-")))
        self.var_temp.set(str(st.get("temperature", "-")))
        self.var_unit.set(f"单位: {st.get('unit_name', '-')}")
        mode = st.get("start_mode")
        if mode is not None and time.monotonic() >= self._mode_hold_until:
            self._set_mode_ui(int(mode))

    def _set_mode_ui(self, mode):
        self._current_mode = int(mode)
        self._mode_syncing = True
        self.var_mode.set(START_MODE_TEXT.get(int(mode), str(mode)))
        self._mode_syncing = False
        self.var_mode_hint.set("" if int(mode) == 1
                               else "非RS485控制: 软件无法启动电批")

    def on_ctrl_mode(self, data):
        self._set_mode_ui(int((data or {}).get("mode", 1)))

    def on_ctrl_mode_error(self, data):
        self.var_mode_hint.set("设置失败: " + str((data or {}).get("message", "")))

    def _apply_start_mode(self):
        if self._mode_syncing:
            return
        text = self.var_mode.get()
        mode = START_MODE_BY_TEXT.get(text, 1)
        if mode == self._current_mode:
            return
        if not messagebox.askyesno(
                "确认切换控制方式",
                f"将电批控制方式切换为「{text}」?\n\n"
                "切换为非 RS485 后, 软件的正转/反转/定时自动测试将无法启动电批。"):
            self._set_mode_ui(self._current_mode)
            return
        self._mode_hold_until = time.monotonic() + 3.0
        self.app.engine.send("set_start_mode", mode)

    def on_meter(self, disp, unit, peak):
        self.var_meter.set(f"{disp:.3f}" if disp is not None else "—")
        self.var_meter_pk.set(f"{peak:.3f}" if peak else "0.000")
        self.var_meter_unit.set(f"单位: {unit or '-'}")

    # ---- 启动/方向按键键值与门槛值 ----
    def _key_regs(self):
        """四个寄存器地址固定内置, 界面上不显示也不允许修改"""
        out = {}
        for k, default in (("sv", 1292), ("dv", 1293), ("st", 89), ("dt", 90)):
            text = str(self.var_kr.get(k).get() if self.var_kr.get(k) else "").strip()
            try:
                out[k] = int(float(text)) if text else default
            except Exception:
                out[k] = default
        return out

    def _write_key_th(self):
        vals = []
        for key, var, name in (("start", self.var_key_start_th, "启动门槛"),
                               ("dir", self.var_key_dir_th, "方向门槛")):
            text = var.get().strip()
            if not text:
                continue
            try:
                vals.append((key, name, int(float(text))))
            except Exception:
                messagebox.showwarning("提示", f"{name}需为整数")
                return
        if not vals:
            messagebox.showwarning("提示", "请先填写启动门槛 / 方向门槛")
            return
        if not ask_admin(self, "写入门槛值"):
            return
        desc = "\n".join(f"{name}: {v}" for _k, name, v in vals)
        if not messagebox.askyesno("确认写入门槛值",
                                   f"确定把下面数值写入控制器吗？\n\n{desc}"):
            return
        for key, _name, val in vals:
            self.app.engine.send("write_key_th", key, val)

    def on_keys(self, data):
        data = data or {}
        err = data.get("error")
        if err:
            tip = "未配置地址" if "未配置" in str(err) else "读取失败"
            self.var_key_start_val.set(tip)
            self.var_key_dir_val.set(tip)
            self.app._append_log("按键键值读取失败: " + str(err))
            return
        for k, var in (("start_value", self.var_key_start_val),
                       ("dir_value", self.var_key_dir_val)):
            v = data.get(k)
            var.set("—" if v is None else str(v))
        # 门槛值以控制器为准实时回显: 在控制器/HMI 上改过也能读回来;
        # 仅当光标正在该输入框编辑时不覆盖, 避免打字被打断
        focused = self.focus_get()
        if data.get("start_th") is not None and focused is not self.ent_key_start_th:
            self.var_key_start_th.set(str(data["start_th"]))
        if data.get("dir_th") is not None and focused is not self.ent_key_dir_th:
            self.var_key_dir_th.set(str(data["dir_th"]))


    def on_record(self, rec):
        if not rec:
            self.var_rec.set("最新记录: 无")
            return
        text = (f"最新记录: {rec.get('year')}-{rec.get('month')}-{rec.get('day')} "
                f"{rec.get('hour')}:{rec.get('minute')}:{rec.get('second')}  "
                f"程序{rec.get('program')} 扭矩={rec.get('torque_nm')} N.m  "
                f"结果={'OK' if rec.get('result') == 1 else 'NG' if rec.get('result') == 2 else '-'}  "
                f"错误码={rec.get('error')}")
        self.var_rec.set(text)

    def on_curve(self, data):
        data = data or {}
        self.chart.update_trace(data.get("values", []), data.get("target"),
                                data.get("angle"), data.get("speed"))

    def on_curve_live(self, data):
        """实时拧紧曲线(扭矩/角度/转速); clear=True 表示拧松后刷新"""
        data = data or {}
        if data.get("clear"):
            self.chart.update_trace([], None, [], [])
            return
        self.chart.update_trace(data.get("values", []), data.get("target"),
                                data.get("angle"), data.get("speed"))

    def on_program_ranges(self, data):
        """按控制器程序(过程1~4)设定的最高扭矩/转速/角度固定曲线纵坐标"""
        data = data or {}
        self.chart.set_curve_ranges(data.get("torque"), data.get("angle"),
                                    data.get("speed"))

    def on_factor(self, data):
        kp = int(data.get("kp") or 0)
        b = int(data.get("b") or 0)
        self.var_kp.set(f"{kp / 10.0:.1f}")
        self.var_b.set(f"{b / 1000.0:.3f}")

    def on_time_synced(self, data):
        self.var_time.set("控制器时间: " + str((data or {}).get("time", "-")))

    # ---- 一键恢复出厂 ----
    def _factory_reset(self):
        if not self.app.engine.connected:
            messagebox.showwarning("提示", "请先连接控制器")
            return
        if not messagebox.askyesno(
                "确认一键恢复出厂",
                "将依次执行:\n"
                "1. 系统参数恢复出厂\n"
                "2. 系统参数全部保存\n"
                "3. 程序参数恢复出厂\n"
                "4. 程序参数全部保存\n\n"
                "现有系统参数和程序参数会被覆盖, 确定继续?"):
            return
        self.btn_factory.config(state="disabled")
        self.var_factory.set("恢复出厂: 执行中…")
        self._factory_busy = True
        self.app.engine.send("factory_reset")
        # 看门狗: 控制器报警/无响应时避免按钮永久停在"执行中"
        self.app.after(25000, self._factory_watchdog)

    def _factory_watchdog(self):
        if not getattr(self, "_factory_busy", False):
            return
        self._factory_busy = False
        self.btn_factory.config(state="normal")
        self.var_factory.set("恢复出厂: 超时未完成")
        self.app._append_log("一键恢复出厂 25 秒未完成: 控制器可能处于报警/无响应状态")
        messagebox.showwarning(
            "恢复出厂超时",
            "控制器 25 秒内没有完成恢复出厂。\n\n"
            "常见原因: 控制器处于报警状态或通讯中断。\n"
            "已恢复按钮可用, 请先清除报警/检查连接后再试。")

    def on_factory_progress(self, data):
        if data:
            self.var_factory.set(
                f"恢复出厂: [{data.get('step')}/{data.get('total')}] "
                f"{data.get('name')}")

    def on_factory_done(self, data):
        self._factory_busy = False
        self.btn_factory.config(state="normal")
        if (data or {}).get("ok"):
            self.var_factory.set("恢复出厂: 已完成")
            messagebox.showinfo(
                "完成", "一键恢复出厂设置已完成 (系统参数、程序参数均已恢复并保存)")
        else:
            self.var_factory.set("恢复出厂: 失败")
            messagebox.showerror(
                "失败", "恢复出厂设置失败:\n" + str((data or {}).get("error", "")))


# ---------------- 站台参数 ----------------
def sample_ng_type(s):
    """NG 类型: 仪表无数据 / 锁附超时 / 偏差超精度; OK 返回空串。
    新记录直接取引擎写入的 ng_type, 旧记录按有效标志和备注推断。"""
    t = (s or {}).get("ng_type")
    if t:
        return str(t)
    if not s.get("valid", True):
        return s.get("invalid_reason") or s.get("note") or "无实测数据"
    if s.get("judge") != "OK":
        return "偏差超精度"
    return ""


def _ng_counts(samples):
    """统计 NG 类型数量: {类型: 数量}"""
    counts = {}
    for s in samples or []:
        if s.get("judge") != "OK":
            k = sample_ng_type(s) or "NG"
            counts[k] = counts.get(k, 0) + 1
    return counts


class CompareChart(ttk.Frame):
    """自动化页的对比曲线(参照 V1.01 曲线显示习惯, 只保留两项数据):
      · 柱状图 = 扭矩测试仪实际测得的峰值扭矩 (每颗螺丝一根柱, OK绿/NG红)
      · 折线图 = 电批控制器显示的扭矩值 (每颗螺丝一个点连线)
    角度/转速等过程量不在本页显示(电批控制器页仍保留完整拧紧过程曲线)。"""

    COL_BAR_OK = "#4CAF50"    # 仪表峰值(合格)
    COL_BAR_NG = "#E53935"    # 仪表峰值(不合格)
    COL_LINE = "#1E88E5"      # 控制器扭矩(折线)
    COL_TEMP = "#8E24AA"      # 电批温度(折线)
    COL_TARGET = "#FB8C00"    # 目标扭矩

    def __init__(self, parent, height=320):
        super().__init__(parent)
        import matplotlib
        matplotlib.use("TkAgg")
        from matplotlib.figure import Figure
        from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
        matplotlib.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei",
                                                  "Arial Unicode MS"]
        matplotlib.rcParams["axes.unicode_minus"] = False
        self.fig = Figure(figsize=(6.2, 3.8), dpi=96, facecolor="#ffffff")
        self.ax = self.fig.add_subplot(111)
        self.ax2 = self.ax.twinx()
        self.fig.subplots_adjust(left=0.085, right=0.90, top=0.90, bottom=0.24)
        # 顶部显示方式切换: 测试仪实际值默认柱状图, 可改为折线图
        self.opt = ttk.Frame(self)
        self.opt.pack(side="top", fill="x", padx=8, pady=(2, 0))
        ttk.Label(self.opt, text="测试仪峰值显示:").pack(side="left")
        self.var_meter_style = tk.StringVar(value="柱状图")
        self.cb_meter = ttk.Combobox(self.opt, textvariable=self.var_meter_style,
                                     values=("柱状图", "折线图"), width=8,
                                     state="readonly")
        self.cb_meter.pack(side="left", padx=(4, 0))
        self.cb_meter.bind("<<ComboboxSelected>>", lambda e: self._schedule())
        # 底部固定栏(滑块 + 范围)先占位, 保证窗口再矮也不会被画布挤掉
        self.footer = ttk.Frame(self)
        self.footer.pack(side="bottom", fill="x")
        # 横向滑动条: 默认跟随最近 N 颗, 可拖动查看历史
        self.scale = ttk.Scale(self.footer, from_=0, to=0, orient="horizontal",
                               command=self._on_scale)
        self.scale.pack(fill="x", padx=10, pady=(2, 0))
        self.var_range = tk.StringVar(value="")
        ttk.Label(self.footer, textvariable=self.var_range, foreground="#666",
                  font=("Microsoft YaHei", 8)).pack(anchor="w", padx=10)
        # 用固定请求尺寸的容器包住画布: 否则画布会不断把所在区域的最小宽度撑大
        self.plotbox = ttk.Frame(self, width=520, height=220)
        self.plotbox.pack(side="top", fill="both", expand=True, padx=4, pady=2)
        self.plotbox.pack_propagate(False)
        self.canvas = FigureCanvasTkAgg(self.fig, master=self.plotbox)
        self.canvas.get_tk_widget().configure(height=120)
        self.canvas.get_tk_widget().pack(fill="both", expand=True)
        self.samples = []
        self.target = None
        self.title = ""
        self._job = None
        self.show_temp = True
        self.show_meter = True      # 测试仪实测值(柱状/折线)
        self.show_ctrl = True       # 控制器显示扭矩(折线)
        self.view_width = 50
        self.view_start = 0
        self.view_end = 0
        self.auto_follow = True
        self.offset = 0
        self._syncing = False
        self._annot = None
        self._window_rows = []
        self.canvas.mpl_connect("motion_notify_event", self._on_motion)
        self.canvas.mpl_connect("axes_leave_event", lambda e: self._hide_tip())
        self._draw()

    def set_show_temp(self, show):
        self.show_temp = bool(show)
        self._schedule()

    def set_visible_series(self, meter=None, ctrl=None, temp=None):
        """勾选要显示的数据: 测试仪实测值 / 控制器扭矩 / 温度, 可任意单个或组合"""
        if meter is not None:
            self.show_meter = bool(meter)
        if ctrl is not None:
            self.show_ctrl = bool(ctrl)
        if temp is not None:
            self.show_temp = bool(temp)
        self._schedule()

    def set_view(self, width, start, end):
        """width=一屏最多显示多少颗; start/end=1 起的始末序号, 都填 0 恢复默认跟随"""
        try:
            self.view_width = max(1, int(float(width or 50)))
        except Exception:
            self.view_width = 50
        try:
            self.view_start = max(0, int(float(start or 0)))
        except Exception:
            self.view_start = 0
        try:
            self.view_end = max(0, int(float(end or 0)))
        except Exception:
            self.view_end = 0
        self.auto_follow = (self.view_start == 0 and self.view_end == 0)
        self._schedule()

    def set_samples(self, samples, target=None, title=None):
        self.samples = list(samples or [])
        if target is not None:
            try:
                self.target = float(target)
            except Exception:
                pass
        if title is not None:
            self.title = str(title)
        self._schedule()

    def set_title(self, title):
        self.title = str(title or "")
        self._schedule()

    def clear(self):
        self.samples = []
        self.title = ""
        self._schedule()

    def save_image(self, path):
        """把当前对比图导出为图片 (PNG/JPG/PDF/SVG)"""
        self.fig.savefig(path, dpi=150, facecolor="#ffffff",
                         bbox_inches="tight")

    def _schedule(self):
        if self._job is None:
            self._job = self.after(150, self._draw)

    def _on_scale(self, value):
        if self._syncing:
            return
        try:
            off = int(round(float(value)))
        except Exception:
            return
        rows = [s for s in self.samples if s.get("valid", True)]
        max_off = max(0, len(rows) - self.view_width)
        self.offset = max(0, min(off, max_off))
        self.auto_follow = self.offset >= max_off
        self._schedule()

    def _on_motion(self, event):
        try:
            if (self._annot is None or event.inaxes not in (self.ax, self.ax2)
                    or event.xdata is None or not self._window_rows):
                self._hide_tip()
                return
            best = min(self._window_rows, key=lambda r: abs(r["x"] - event.xdata))
            if abs(best["x"] - event.xdata) > 0.48:
                self._hide_tip()
                return

            def fmt(v, unit="", nd=3):
                return "-" if v is None else f"{v:.{nd}f}{unit}"

            judge = best.get("judge") or "-"
            ngt = best.get("ng_type") or ""
            src_txt = ("扭矩测试仪" if best.get("source", "meter") == "meter"
                       else "控制器(离线模式)")
            self._annot.set_text(
                f"数据来源: {src_txt}\n"
                f"扭矩测试仪: {fmt(best['meter'], ' N·m')}\n"
                f"控制器显示: {fmt(best['ctrl'], ' N·m')}\n"
                f"记录温度: {fmt(best['temp'], ' ℃', 1)}\n"
                f"判定: {judge}" + (f"（{ngt}）" if ngt else ""))
            # 跟随鼠标正上方: 用显示坐标换算回主轴数据坐标, 悬停温度轴时也不会错位
            try:
                mx, my = self.ax.transData.inverted().transform((event.x, event.y))
            except Exception:
                mx, my = best["x"], 0
            x0, x1 = self.ax.get_xlim()
            y0, y1 = self.ax.get_ylim()
            span = max(1e-9, x1 - x0)
            frac = (mx - x0) / span
            ha = "center"
            dx = 0
            if frac < 0.08:
                ha, dx = "left", 8
            elif frac > 0.92:
                ha, dx = "right", -8
            below = my > y1 - (y1 - y0) * 0.22
            self._annot.xy = (mx, my)
            self._annot.set_ha(ha)
            self._annot.set_va("top" if below else "bottom")
            self._annot.set_position((dx, -14 if below else 16))
            self._annot.set_visible(True)
            self.canvas.draw_idle()
        except Exception:
            pass

    def _hide_tip(self):
        try:
            if self._annot is not None and self._annot.get_visible():
                self._annot.set_visible(False)
                self.canvas.draw_idle()
        except Exception:
            pass

    def _draw(self):
        self._job = None
        ax, ax2 = self.ax, self.ax2
        ax.clear()
        ax2.clear()
        ax.set_facecolor("#ffffff")
        ax.grid(True, axis="y", linestyle="--", linewidth=0.6, alpha=0.45)
        ax.set_axisbelow(True)
        for s in ("top", "right"):
            ax.spines[s].set_visible(False)
        ax.tick_params(labelsize=8)
        ax.set_xlabel("测试序号", fontsize=9)
        ax.set_ylabel("扭矩 (N·m)", fontsize=9)
        title = self.title or "扭矩对比: 柱=测试仪峰值 / 折线=控制器显示"
        ax.set_title(title, fontsize=10.5, fontweight="bold", color="#333", pad=8)
        rows = [s for s in self.samples if s.get("valid", True)]
        if not rows:
            ax.text(0.5, 0.5, "点击「开始测试」后显示\n柱=测试仪峰值  折线=控制器扭矩  温度=电批温度",
                    transform=ax.transAxes, ha="center", va="center",
                    fontsize=10, color="#999")
            ax2.set_visible(False)
            self._window_rows = []
            self.var_range.set("")
            self._syncing = True
            self.scale.configure(to=0, state="disabled")
            self.scale.set(0)
            self._syncing = False
            self._annot = ax.annotate(
                "", xy=(0, 0), xytext=(0, 16), textcoords="offset points",
                ha="center", va="bottom", annotation_clip=False,
                bbox=dict(boxstyle="round,pad=0.35", fc="#FFFDE7", ec="#999",
                          alpha=0.97),
                fontsize=8, color="#333", zorder=1000, visible=False)
            self.canvas.draw_idle()
            return

        total = len(rows)
        width = max(1, int(self.view_width))
        fixed = (self.view_start > 0 or self.view_end > 0)
        if fixed:
            if self.view_start and self.view_end:
                s0 = max(0, self.view_start - 1)
                e0 = min(total, self.view_end)
            elif self.view_start:
                s0 = max(0, self.view_start - 1)
                e0 = min(total, s0 + width)
            else:
                e0 = min(total, self.view_end)
                s0 = max(0, e0 - width)
            if e0 <= s0:
                s0 = max(0, e0 - width)
                e0 = min(total, s0 + width)
        else:
            max_off = max(0, total - width)
            if self.auto_follow:
                self.offset = max_off
            self.offset = max(0, min(self.offset, max_off))
            s0 = self.offset
            e0 = min(total, s0 + width)
        window = rows[s0:e0]
        if not window:
            window = rows[-width:]
            s0 = max(0, total - len(window))
            e0 = total

        # 横向滑动条状态
        max_off = max(0, total - width)
        self._syncing = True
        if fixed or max_off <= 0:
            self.scale.configure(to=max_off, state="disabled")
        else:
            self.scale.configure(to=max_off, state="normal")
        self.scale.set(self.offset if not fixed else 0)
        self._syncing = False
        self.var_range.set(f"显示 {s0 + 1}-{e0} / 共 {total} 颗"
                           + (" (固定范围)" if fixed else " (可拖动查看)"))

        xs = [float(s.get("seq") or (s0 + i + 1)) for i, s in enumerate(window)]
        bars = [s.get("meter_nm") for s in window]
        line = [s.get("ctrl_nm") for s in window]
        # 勾选控制: 没勾的数据整条不画(测试仪实测值 / 控制器扭矩)
        if not self.show_meter:
            bars = [None] * len(bars)
        if not self.show_ctrl:
            line = [None] * len(line)
        temps = [s.get("temp_c") for s in window]
        judges = [s.get("judge") for s in window]
        ng_types = [sample_ng_type(s) for s in window]
        ok_bars = [(x, b if b is not None else 0) for x, b, j in zip(xs, bars, judges)
                   if j == "OK"]
        ng_bars = [(x, b if b is not None else 0) for x, b, j in zip(xs, bars, judges)
                   if j != "OK"]
        meter_line = (self.var_meter_style.get() == "折线图")
        if meter_line:
            # 折线图模式: 测试仪实际值用绿色折线, NG 点用红色圆点标出
            px = [x for x, b in zip(xs, bars) if b is not None]
            py = [b for b in bars if b is not None]
            if px:
                ax.plot(px, py, "-o", color=self.COL_BAR_OK, linewidth=1.5,
                        markersize=4.2, markerfacecolor="white",
                        markeredgewidth=1.1, label="测试仪峰值")
            nx = [x for x, b, j in zip(xs, bars, judges)
                  if b is not None and j != "OK"]
            ny = [b for b, j in zip(bars, judges) if b is not None and j != "OK"]
            if nx:
                ax.plot(nx, ny, "o", color=self.COL_BAR_NG, markersize=6.5,
                        markeredgecolor="#ffffff", markeredgewidth=0.6,
                        linestyle="none", label="测试仪峰值 NG")
        else:
            if ok_bars:
                ax.bar([p[0] for p in ok_bars], [p[1] for p in ok_bars], width=0.66,
                       color=self.COL_BAR_OK, alpha=0.88, edgecolor="#ffffff",
                       linewidth=0.5, label="测试仪峰值 OK")
            if ng_bars:
                ax.bar([p[0] for p in ng_bars], [p[1] for p in ng_bars], width=0.66,
                       color=self.COL_BAR_NG, alpha=0.9, edgecolor="#ffffff",
                       linewidth=0.5, label="测试仪峰值 NG")
        lx = [x for x, v in zip(xs, line) if v is not None]
        ly = [v for v in line if v is not None]
        if lx:
            ax.plot(lx, ly, "-o", color=self.COL_LINE, linewidth=1.5,
                    markersize=4.2, markerfacecolor="white",
                    markeredgewidth=1.1, label="控制器显示扭矩")
        # 离线(控制器)段: 用灰色空心方块标出, 与仪表实测柱区分, 一眼看出哪段没有仪表
        cx = [x for x, s in zip(xs, window)
              if self.show_ctrl and (s.get("source") or "meter") == "ctrl"
              and s.get("use_nm") is not None]
        cy = [s.get("use_nm") for s in window
              if self.show_ctrl and (s.get("source") or "meter") == "ctrl"
              and s.get("use_nm") is not None]
        if cx:
            ax.plot(cx, cy, "s", color="#7a7a7a", markersize=6.0,
                    markerfacecolor="none", markeredgewidth=1.3,
                    linestyle="none", label="离线(控制器扭矩)")
            # 离线区间用浅灰底色标出
            try:
                starts = [x for i, x in enumerate(cx)
                          if i == 0 or cx[i] - cx[i - 1] > 1.01]
                ends = [x for i, x in enumerate(cx)
                        if i == len(cx) - 1 or cx[i + 1] - cx[i] > 1.01]
                for a, b in zip(starts, ends):
                    ax.axvspan(a - 0.5, b + 0.5, color="#9e9e9e", alpha=0.10,
                               linewidth=0)
            except Exception:
                pass
        # 电批温度: 右侧独立纵轴, 紫色折线, 可在页面勾选显示/隐藏
        temp_vals = [t for t in temps if t is not None]
        if self.show_temp and temp_vals:
            ax2.set_visible(True)
            tx = [x for x, t in zip(xs, temps) if t is not None]
            ty = [t for t in temps if t is not None]
            ax2.plot(tx, ty, "-s", color=self.COL_TEMP, linewidth=1.4,
                     markersize=3.6, markerfacecolor="white",
                     markeredgewidth=1.0, label="电批温度")
            ax2.yaxis.set_label_position("right")
            ax2.yaxis.set_ticks_position("right")
            ax2.set_ylabel("温度 (℃)", color=self.COL_TEMP, fontsize=9,
                           labelpad=6)
            ax2.tick_params(axis="y", labelsize=8, colors=self.COL_TEMP,
                            labelright=True, labelleft=False)
            ax2.spines["left"].set_visible(False)
            ax2.spines["right"].set_visible(True)
            ax2.spines["right"].set_color(self.COL_TEMP)
            lo, hi = min(ty), max(ty)
            pad = max(1.0, (hi - lo) * 0.25)
            ax2.set_ylim(lo - pad, hi + pad)
            ax2.spines["top"].set_visible(False)
            ax2.spines["right"].set_color(self.COL_TEMP)
        else:
            ax2.set_visible(False)
        # 柱顶数值(折线图模式下不标注; 点数多时只标 NG 和每 1/10 颗, 避免顶部一片数字)
        show_every = 1 if len(window) <= 12 else max(1, len(window) // 10)
        vertical = len(window) > 12
        if not meter_line:
            for i, (x, v) in enumerate(zip(xs, bars)):
                if v is None:
                    continue
                if judges[i] == "OK" and len(window) > 12 and i % show_every:
                    continue
                ax.annotate(f"{v:.3f}", (x, v), textcoords="offset points",
                            xytext=(0, 4), ha="center", va="bottom",
                            fontsize=6.6, color="#444",
                            rotation=90 if vertical else 0)
        # 目标扭矩线: 图例统一叫「目标扭矩」, 具体数值标在线左侧(白底避免与柱顶数字重叠)
        targets = []
        for s in window:
            t = s.get("target_nm")
            if t is not None and not any(abs(t - x) < 1e-9 for x in targets):
                targets.append(float(t))
        for i, t in enumerate(targets):
            ax.axhline(t, color=self.COL_TARGET, linestyle="--",
                       linewidth=1.2, label="目标扭矩" if i == 0 else None)
            ax.annotate(f"{t:g}", xy=(0.002, t),
                        xycoords=("axes fraction", "data"),
                        xytext=(0, 4), textcoords="offset points",
                        ha="left", va="bottom", fontsize=7.2,
                        color=self.COL_TARGET, zorder=7,
                        bbox=dict(boxstyle="round,pad=0.15", fc="#ffffff",
                                  ec="none", alpha=0.85))
        h1, l1 = ax.get_legend_handles_labels()
        h2, l2 = ax2.get_legend_handles_labels() if ax2.get_visible() else ([], [])
        ax.legend(h1 + h2, l1 + l2, loc="upper center",
                  bbox_to_anchor=(0.5, -0.16), ncol=5, fontsize=7.6,
                  frameon=False)
        ax.set_xlim(min(xs) - 0.8, max(xs) + 0.8)
        vals = [v for v in (bars + line) if v is not None]
        if vals:
            hi = max(max(vals), max(targets) if targets else 0)
            ax.set_ylim(0, hi * 1.22 if hi > 0 else 1.0)
        if len(window) <= 30:
            ticks = xs
        else:
            step = max(1, len(window) // 15)
            ticks = xs[::step]
        ax.set_xticks(ticks)
        ax.set_xticklabels([f"{int(x)}" for x in ticks], fontsize=7)
        # 鼠标悬停提示数据(含判定与 NG 类型)
        self._window_rows = [
            {"x": x, "meter": b, "ctrl": l, "temp": t, "judge": j, "ng_type": n,
             "source": (s.get("source") or "meter"), "use_nm": s.get("use_nm")}
            for x, b, l, t, j, n, s in zip(xs, bars, line, temps, judges,
                                           ng_types, window)]
        self._annot = ax.annotate(
            "", xy=(0, 0), xytext=(0, 16), textcoords="offset points",
            ha="center", va="bottom", annotation_clip=False,
            bbox=dict(boxstyle="round,pad=0.35", fc="#FFFDE7", ec="#999",
                      alpha=0.97),
            fontsize=8, color="#333", zorder=1000, visible=False)
        self.canvas.draw_idle()


class ModelPicker(object):
    """电批型号输入框: 输入型号名(或前几个字母/任意片段)后才在下方弹出型号库里
    匹配的型号, 鼠标点击即写入; 未输入时不弹出。
    输入框内用灰色提示"输入选择"(真实文字, 不覆盖边框), 开始输入后消失。
    只能写入型号库里已有的型号(型号库里没有的保存时会拒绝)。"""

    def __init__(self, parent, var, models, width=22, rows=8,
                 on_pick=None, placeholder="输入选择"):
        self.var = var
        self.models = list(models or [])
        self.rows = rows
        self.on_pick = on_pick
        self.placeholder = placeholder
        self._shown = []
        self._visible = False
        self._ph = False
        self._syncing = False
        self.entry = tk.Entry(parent, textvariable=var, width=width,
                              font=("Microsoft YaHei", 10), relief="solid",
                              bd=1, highlightthickness=0, bg="white")
        # 联想列表: 带边框的下拉面板(与普通输入框区分), 行高按实际字体计算,
        # 下方空间不够时限制行数并可滚动, 保证最下面一项完整显示
        self.popup = tk.Frame(parent, bd=0, highlightthickness=1,
                              highlightbackground="#8f8f8f",
                              highlightcolor="#8f8f8f", background="white")
        self.listbox = tk.Listbox(self.popup, exportselection=False,
                                  activestyle="dotbox",
                                  font=("Microsoft YaHei", 10),
                                  borderwidth=0, highlightthickness=0,
                                  selectbackground="#0a66c2",
                                  selectforeground="white")
        self.vsb = ttk.Scrollbar(self.popup, orient="vertical",
                                 command=self.listbox.yview)
        self.listbox.configure(yscrollcommand=self.vsb.set)
        self.listbox.pack(side="left", fill="both", expand=True)
        self.listbox.bind("<ButtonRelease-1>", self._pick)
        self.listbox.bind("<Return>", self._pick)
        self.listbox.bind("<Escape>", lambda e: self.hide())
        self.listbox.bind("<MouseWheel>", self._popup_wheel)
        self.entry.bind("<KeyPress>", self._on_key_press)
        self.entry.bind("<KeyRelease>", self._on_key)
        self.entry.bind("<Return>", self._pick)
        self.entry.bind("<Escape>", lambda e: self.hide())
        self.entry.bind("<FocusIn>", self._on_key)
        self.entry.bind("<FocusOut>", lambda e: self.entry.after(
            250, self._hide_if_idle))
        try:
            self.var.trace_add("write", self._on_var_write)
        except Exception:
            pass
        self._apply_placeholder()

    # ---- 输入框内的灰色提示 ----
    def _on_var_write(self, *args):
        if self._syncing:
            return
        if self.var.get().strip():
            self._ph = False
            self.entry.configure(fg="#000000")
        else:
            self._apply_placeholder()

    def _apply_placeholder(self):
        if self.var.get().strip():
            return
        self._syncing = True
        self.var.set(self.placeholder)
        self._syncing = False
        self._ph = True
        self.entry.configure(fg="#999999")
        try:
            self.entry.icursor(0)
        except Exception:
            pass

    def _clear_placeholder(self):
        if not self._ph:
            return
        self._syncing = True
        self.var.set("")
        self._syncing = False
        self._ph = False
        self.entry.configure(fg="#000000")

    def value(self):
        """真实输入值(提示文字不算)"""
        return "" if self._ph else self.var.get().strip()

    # ---- 内部 ----
    def set_models(self, models):
        self.models = list(models or [])
        if self._visible:
            self._refresh()

    def _matches(self, kw):
        kw = (kw or "").strip().lower()
        names = [str(m.get("name") or "") for m in self.models]
        if not kw:
            return []
        starts = [n for n in names if n.lower().startswith(kw)]
        others = [n for n in names if kw in n.lower() and n not in starts]
        return (starts + others)[:self.rows * 6]

    def _label(self, name):
        for m in self.models:
            if str(m.get("name") or "") == name:
                code = str(m.get("code") or "").strip()
                return f"{name}    [编号 {code}]" if code else name
        return name

    def _refresh(self):
        kw = self.value()
        if not kw:
            self.hide()
            return
        names = self._matches(kw)
        self._shown = names
        self.listbox.delete(0, "end")
        for n in names:
            self.listbox.insert("end", self._label(n))
        if not names:
            self.hide()
            return
        self._show()

    def _show(self):
        """弹出下拉面板: 宽度按最长型号名计算并保证不超出父窗口;
        高度按下方剩余空间与行高计算, 完整显示整行(超出可滚动)。"""
        try:
            self.entry.update_idletasks()
            labels = [self.listbox.get(i) for i in range(self.listbox.size())]
            font = tkfont.Font(font=self.listbox.cget("font"))
            need = max([font.measure(t) for t in labels] or [200]) + 34
            master = self.entry.master
            mw = max(1, master.winfo_width())
            x = self.entry.winfo_x()
            w = max(self.entry.winfo_width(), need)
            if x + w > mw - 4:
                w = min(w, max(200, mw - 8))
                x = max(0, mw - w - 4)
            # 行高: 用"1 行"时的实际高度, 保证最后一行不被截断
            self.listbox.configure(height=1)
            self.entry.update_idletasks()
            row_h = max(16, self.listbox.winfo_reqheight())
            below = self.entry.winfo_y() + self.entry.winfo_height() + 2
            # 可用高度按整个窗口算(列表可以盖在下面的输入框上),
            # 并给底部按钮栏留出空间
            try:
                win = self.entry.winfo_toplevel()
                bottom_y = (self.entry.winfo_rooty() - win.winfo_rooty()
                            + self.entry.winfo_height())
                avail = win.winfo_height() - bottom_y - 50
            except Exception:
                avail = master.winfo_height() - below - 8
            max_rows = max(3, int(max(row_h * 3, avail) // row_h))
            rows = min(len(labels), self.rows, max_rows)
            self.listbox.configure(height=rows)
            if len(labels) > rows:
                self.vsb.pack(side="right", fill="y")
            else:
                self.vsb.pack_forget()
            self.entry.update_idletasks()
            self.popup.place(x=x, y=below, width=w,
                             height=rows * row_h + 2)
            self.popup.lift()
            self._visible = True
        except Exception:
            pass

    def _popup_wheel(self, event):
        self.listbox.yview_scroll(int(-event.delta / 120), "units")
        return "break"

    def hide(self):
        try:
            self.popup.place_forget()
        except Exception:
            pass
        self._visible = False

    def _hide_if_idle(self):
        try:
            focused = self.entry.focus_get()
        except Exception:
            focused = None
        if focused is self.entry or focused is self.listbox:
            return
        self.hide()
        if not self.var.get().strip():
            self._apply_placeholder()

    def _on_key_press(self, event=None):
        if event is not None and getattr(event, "keysym", "") in (
                "Return", "Escape", "Tab", "Up", "Down", "Left", "Right",
                "Home", "End", "Shift_L", "Shift_R", "Control_L", "Control_R",
                "Alt_L", "Alt_R"):
            return
        self._clear_placeholder()

    def _on_key(self, event=None):
        if event is not None and getattr(event, "keysym", "") == "Escape":
            self.hide()
            return
        if not self.value():
            self.hide()          # 未输入内容: 不显示列表
            return
        self._refresh()

    def _pick(self, event=None):
        if event is not None and event.widget is self.listbox:
            sel = self.listbox.curselection()
            if not sel:
                return
            name = self._shown[sel[0]]
        else:
            if not self._shown:
                self._refresh()
            if not self._shown:
                return
            sel = self.listbox.curselection()
            idx = sel[0] if sel else 0
            if idx >= len(self._shown):
                return
            name = self._shown[idx]
        self._ph = False
        self.entry.configure(fg="#000000")
        self.var.set(name)
        self.hide()
        if callable(self.on_pick):
            self.on_pick(name)
        try:
            self.entry.icursor("end")
        except Exception:
            pass


class StationDialog(tk.Toplevel):
    """工作台编辑弹窗: 校验/老化目标扭矩可增删, 超出高度时在框内滚动"""

    def __init__(self, parent, station, models, on_save, is_new=False):
        super().__init__(parent)
        self.title("编辑工作台")
        self.transient(parent.winfo_toplevel())
        self.grab_set()
        self.resizable(True, True)
        self.minsize(1080, 560)
        self.models = models or []
        self.on_save = on_save
        self.is_new = is_new
        self.old_id = station.get("id")
        self.v = {}
        self.calib_rows = []
        self.aging_rows = []
        self._calib_syncing = False
        # 弹窗内文字整体放大一档
        style = ttk.Style(self)
        style.configure("Dlg.TLabelframe.Label",
                        font=("Microsoft YaHei", 10, "bold"))
        style.configure("Dlg.TButton", font=("Microsoft YaHei", 10))
        style.configure("Dlg.TCheckbutton", font=("Microsoft YaHei", 10))
        self._build()
        self._load(station)
        self.update_idletasks()
        top = parent.winfo_toplevel()
        pw = max(1, top.winfo_width())
        ph = max(1, top.winfo_height())
        w = min(1180, max(1080, pw - 40))
        h = min(780, max(620, ph - 70))
        try:
            px = top.winfo_rootx() + max(0, (pw - w) // 2)
            py = top.winfo_rooty() + max(0, (ph - h) // 2)
        except Exception:
            px, py = 80, 60
        self.geometry("%dx%d+%d+%d" % (w, h, px, py))

    # ---- 基础控件 ----
    def _ent(self, parent, key, r, c, width=12):
        ttk.Label(parent, text=key + ":", font=("Microsoft YaHei", 10)).grid(
            row=r, column=c * 2, sticky="e", padx=(6, 2), pady=4)
        v = tk.StringVar()
        self.v[key] = v
        ttk.Entry(parent, textvariable=v, width=width,
                  font=("Microsoft YaHei", 10)).grid(
            row=r, column=c * 2 + 1, sticky="w", padx=(0, 6))
        return v

    def _cb(self, parent, key, r, c, values, width=12):
        ttk.Label(parent, text=key + ":", font=("Microsoft YaHei", 10)).grid(
            row=r, column=c * 2, sticky="e", padx=(6, 2), pady=4)
        v = tk.StringVar()
        self.v[key] = v
        ttk.Combobox(parent, textvariable=v, values=values, width=width,
                     state="readonly", font=("Microsoft YaHei", 10)).grid(
            row=r, column=c * 2 + 1, sticky="w", padx=(0, 6))
        return v

    def _scroll_box(self, parent, height):
        outer = ttk.Frame(parent)
        outer.pack(fill="x", padx=4, pady=(2, 0))
        bg = ttk.Style().lookup("TFrame", "background") or "#f0f0f0"
        canvas = tk.Canvas(outer, height=height, highlightthickness=0,
                           bd=0, bg=bg)
        vsb = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        inner = ttk.Frame(canvas)
        win = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>",
                   lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",
                    lambda e: canvas.itemconfigure(win, width=e.width))
        # 鼠标滚轮: 停在输入框上也能滚动(输入框不在 canvas 事件链上, 临时 bind_all)
        canvas.bind("<Enter>", lambda e: canvas.bind_all(
            "<MouseWheel>",
            lambda ev: canvas.yview_scroll(int(-ev.delta / 120), "units")))
        canvas.bind("<Leave>", lambda e: canvas.unbind_all("<MouseWheel>"))
        canvas.bind("<MouseWheel>",
                    lambda e: canvas.yview_scroll(int(-e.delta / 120), "units"))
        return inner

    def _relabel(self, rows, prefix, host, cols):
        for c in range(cols):
            host.columnconfigure(c, weight=1)
        for i, rec in enumerate(rows, 1):
            rec["label"].configure(text=f"{prefix}{i}:")
            rec["frame"].grid(row=(i - 1) // cols, column=(i - 1) % cols,
                              sticky="ew", padx=(2, 4), pady=1)

    def _calib_add(self, value=""):
        row = ttk.Frame(self.calib_host)
        row.columnconfigure(1, weight=1)
        lbl = ttk.Label(row, text="目标:", width=5, anchor="e",
                        font=("Microsoft YaHei", 10))
        lbl.grid(row=0, column=0, padx=(2, 2), pady=2)
        var = tk.StringVar(value=str(value))
        ent = ttk.Entry(row, textvariable=var, width=8,
                        font=("Microsoft YaHei", 10))
        ent.grid(row=0, column=1, sticky="ew")
        rec = {"frame": row, "var": var, "label": lbl, "entry": ent,
               "del": None}
        btn = _btn(row, "×", lambda r=rec: self._calib_del(r))
        btn.grid(row=0, column=2, padx=(3, 1))
        rec["del"] = btn
        self.calib_rows.append(rec)
        self._relabel(self.calib_rows, "目标", self.calib_host, 3)
        self._sync_calib_mode()
        return rec

    def _calib_del(self, rec):
        if rec not in self.calib_rows:
            return
        rec["frame"].destroy()
        self.calib_rows.remove(rec)
        if not self.calib_rows:
            self._calib_add()
        else:
            self._relabel(self.calib_rows, "目标", self.calib_host, 3)

    def _aging_add(self, target="", count=""):
        if len(self.aging_rows) >= AGING_TARGET_MAX:
            messagebox.showinfo("提示", f"最多支持 {AGING_TARGET_MAX} 个老化目标",
                                parent=self)
            return None
        row = ttk.Frame(self.aging_host)
        row.columnconfigure(1, weight=2)
        row.columnconfigure(3, weight=1)
        lbl = ttk.Label(row, text="目标:", width=5, anchor="e",
                        font=("Microsoft YaHei", 10))
        lbl.grid(row=0, column=0, padx=(2, 2), pady=2)
        tv = tk.StringVar(value=str(target))
        ttk.Entry(row, textvariable=tv, width=7,
                  font=("Microsoft YaHei", 10)).grid(
            row=0, column=1, sticky="ew")
        clabel = ttk.Label(row, text="分钟:" if self._aging_is_time() else "次数:",
                           font=("Microsoft YaHei", 10))
        clabel.grid(row=0, column=2, padx=(3, 1))
        cv = tk.StringVar(value=str(count))
        ttk.Entry(row, textvariable=cv, width=6,
                  font=("Microsoft YaHei", 10)).grid(
            row=0, column=3, sticky="ew")
        rec = {"frame": row, "target": tv, "count": cv, "label": lbl,
               "clabel": clabel}
        _btn(row, "×", lambda r=rec: self._aging_del(r)).grid(
            row=0, column=4, padx=(3, 1))
        self.aging_rows.append(rec)
        self._relabel(self.aging_rows, "目标", self.aging_host, 2)
        return rec

    def _aging_del(self, rec):
        if rec not in self.aging_rows:
            return
        rec["frame"].destroy()
        self.aging_rows.remove(rec)
        if not self.aging_rows:
            self._aging_add()
        else:
            self._relabel(self.aging_rows, "目标", self.aging_host, 2)

    # ---- 界面 ----
    def _sync_scroll(self, inner):
        """滚动区高度跟随内容: 内容不足一屏时不准往下滚(否则顶部会空出来),
        内容超过一屏才允许滚动, 且滚到底恰好看到最后一行。"""
        try:
            self.update_idletasks()
            need = inner.winfo_reqheight()
            view = max(1, self.canvas.winfo_height())
            width = max(1, self.canvas.winfo_width())
            self.canvas.configure(scrollregion=(0, 0, width, max(need, view)))
            if need <= view:
                self.canvas.yview_moveto(0)
        except Exception:
            pass

    def _wheel(self, event):
        try:
            g = self.grab_current()
            if g is not None and g is not self:
                # 下拉列表等弹出窗口正持有 grab: 此时不要滚动页面,
                # 否则页面滚走了、下拉框还浮在原来的屏幕位置(看起来"停在原位")
                return "break"
            self.canvas.yview_scroll(int(-event.delta / 120), "units")
            return "break"
        except Exception:
            return None

    def _build(self):
        # 底部按钮固定, 其余内容放在一个整体滚动区里
        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=10, pady=8, side="bottom")
        ttk.Button(bar, text="保存", command=self._save,
                   style="Dlg.TButton").pack(side="right", padx=6)
        ttk.Button(bar, text="取消", command=self.destroy,
                   style="Dlg.TButton").pack(side="right")
        ttk.Separator(self, orient="horizontal").pack(fill="x", side="bottom")
        body = ttk.Frame(self)
        body.pack(fill="both", expand=True)
        bg = ttk.Style().lookup("TFrame", "background") or "#f0f0f0"
        self.canvas = tk.Canvas(body, highlightthickness=0, bd=0, bg=bg)
        vsb = ttk.Scrollbar(body, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        inner = ttk.Frame(self.canvas)
        win = self.canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda e: self._sync_scroll(inner))
        self.canvas.bind("<Configure>",
                         lambda e: (self.canvas.itemconfigure(win, width=e.width),
                                    self._sync_scroll(inner)))
        self.bind("<MouseWheel>", self._wheel)
        self.after(120, lambda: self._sync_scroll(inner))

        top = ttk.Frame(inner)
        top.pack(fill="x", padx=10, pady=(10, 4))
        # 编号不再显示(由所选电批型号的「型号编号」自动带出)
        self.v["编号"] = tk.StringVar()
        # 第一行: 名称 + 型号(输入联想) + 程序号 + 循环次数
        self._ent(top, "名称", 0, 0, 14)
        ttk.Label(top, text="型号:", font=("Microsoft YaHei", 10)).grid(
            row=0, column=2, sticky="e", padx=(6, 2), pady=4)
        self.v["型号"] = tk.StringVar()
        # 型号: 直接输入型号(前几个字母/片段), 有输入才在下方列出匹配项;
        # 不提供下拉框, 型号再多也能用关键词快速找到
        self.model_picker = ModelPicker(
            top, self.v["型号"], self.models, width=18, rows=8,
            placeholder="输入选择", on_pick=lambda _n: self._sync_station_id())
        self.model_picker.entry.grid(row=0, column=3, sticky="w", padx=(0, 6))
        # 型号一变就重算"自动点位"提示(自动模式)
        try:
            self.v["型号"].trace_add("write",
                                     lambda *a: self._refresh_calib_auto())
        except Exception:
            pass
        self._ent(top, "程序号", 0, 2, 8)
        self._ent(top, "循环次数", 0, 3, 8)
        self._cb(top, "协议", 1, 0, ("TCP", "RTU"), 8)
        self._ent(top, "IP", 1, 1, 16)
        self._ent(top, "端口", 1, 2, 8)
        self._cb(top, "仪表单位", 1, 3, ("N.m", "Kgf.cm", "lbf.in"), 8)
        self._ent(top, "COM", 2, 0, 8)
        self._ent(top, "波特率", 2, 1, 10)
        self._cb(top, "校验位", 2, 2, ("None", "Even", "Odd"), 8)
        self._cb(top, "停止位", 2, 3, ("One", "Two"), 8)
        self._ent(top, "正转等待(s)", 3, 0, 8)
        self._ent(top, "反转时间(s)", 3, 1, 8)
        self._ent(top, "拧紧超时(s)", 3, 2, 8)
        self._ent(top, "精度%", 3, 3, 8)
        opt = ttk.Frame(top)
        opt.grid(row=4, column=0, columnspan=8, sticky="w", pady=(4, 0))
        self.v["启用循环"] = tk.BooleanVar(value=False)
        ttk.Checkbutton(opt, text="启用循环", variable=self.v["启用循环"],
                        style="Dlg.TCheckbutton").pack(side="left", padx=(6, 14))
        self.v["自动设上下限"] = tk.BooleanVar(value=True)
        ttk.Checkbutton(opt, text="自动设控制器上下限",
                        variable=self.v["自动设上下限"],
                        style="Dlg.TCheckbutton").pack(side="left", padx=(0, 14))
        self.v["是否需要校验"] = tk.BooleanVar(value=True)
        ttk.Checkbutton(opt, text="是否需要校验",
                        variable=self.v["是否需要校验"],
                        style="Dlg.TCheckbutton").pack(side="left")

        sec1 = ttk.LabelFrame(inner, text="校验", style="Dlg.TLabelframe")
        sec1.pack(fill="x", padx=10, pady=(6, 2))
        mrow1 = ttk.Frame(sec1)
        mrow1.pack(fill="x", padx=6, pady=(4, 0))
        ttk.Label(mrow1, text="校准取点:",
                  font=("Microsoft YaHei", 10)).pack(side="left", padx=(2, 2))
        self.v["校准模式"] = tk.StringVar(value="自动(按量程)")
        cb1 = ttk.Combobox(mrow1, textvariable=self.v["校准模式"],
                           values=("自动(按量程)", "手动(用下列点位)"),
                           width=16, state="readonly",
                           font=("Microsoft YaHei", 10))
        cb1.pack(side="left")
        cb1.bind("<<ComboboxSelected>>",
                 lambda e: self._sync_calib_mode(clear_manual=True))
        ttk.Label(mrow1, text="自动=电批量程(上限-下限)的 10/25/50/75/90% 五点; "
                              "手动=按下面填写的点位(至少 2 点)",
                  font=("Microsoft YaHei", 9),
                  foreground="#888").pack(side="left", padx=(6, 0))
        # 自动模式: 直接显示按量程算出来的点位(只读), 避免以为"只填了一个目标"
        self.lbl_calib_auto = ttk.Label(
            sec1, text="", font=("Microsoft YaHei", 10),
            foreground="#1a5fb4", wraplength=980, justify="left")
        self.lbl_calib_auto.pack(anchor="w", padx=8, pady=(4, 2))
        self.calib_box = ttk.Frame(sec1)
        self.calib_box.pack(fill="x", padx=2)
        self.calib_host = ttk.Frame(self.calib_box)
        self.calib_host.pack(fill="x", padx=2)
        self.btn_calib_add = _btn(self.calib_box, "＋ 增加校验点", self._calib_add)
        self.btn_calib_add.pack(anchor="w", padx=6, pady=4)
        # 校准相关参数统一放在校验容器内
        cset = ttk.Frame(sec1)
        cset.pack(fill="x", padx=6, pady=(0, 4))
        self.calib_cset = cset
        ttk.Label(cset, text="校准次数:",
                  font=("Microsoft YaHei", 10)).pack(side="left", padx=(2, 2))
        self.v["校准次数"] = tk.StringVar()
        ttk.Entry(cset, textvariable=self.v["校准次数"], width=6,
                  font=("Microsoft YaHei", 10)).pack(side="left")
        ttk.Label(cset, text="上下限±%:",
                  font=("Microsoft YaHei", 10)).pack(side="left", padx=(12, 2))
        self.v["上下限±%"] = tk.StringVar()
        ttk.Entry(cset, textvariable=self.v["上下限±%"], width=6,
                  font=("Microsoft YaHei", 10)).pack(side="left")
        ttk.Label(sec1, text="上下限 = 校准阶段控制器上限/下限相对目标的百分比; "
                             "每点采集「校准次数」颗, 采完立即拟合并写入控制器补偿, "
                             "随后同点位强制复测验证. "
                             "自动模式: 取点区间 = 电批型号扭矩范围(下限~上限), "
                             "按 10/25/50/75/90% 取五点(跨度不足上限 20% 时降为 "
                             "10/50/90% 三点, 仍保留高扭矩端); 测试仪只作物理上限"
                             "(不超 95%FS、不低于 2%FS), 型号上限超出时校准到 95%FS 并提示. "
                             "手动模式: 按下面点位(至少 2 点, 建议 3~5 点, 限 ≤95%FS)",
                  font=("Microsoft YaHei", 9),
                  foreground="#888", wraplength=980).pack(anchor="w", padx=8, pady=(0, 4))

        sec2 = ttk.LabelFrame(inner, text="老化", style="Dlg.TLabelframe")
        sec2.pack(fill="x", padx=10, pady=(4, 8))
        mrow = ttk.Frame(sec2)
        mrow.pack(fill="x", padx=4, pady=(4, 0))
        ttk.Label(mrow, text="老化方式:",
                  font=("Microsoft YaHei", 10)).pack(side="left", padx=(2, 4))
        self.v["老化方式"] = tk.StringVar(value="按次数")
        cb = ttk.Combobox(mrow, textvariable=self.v["老化方式"],
                          values=("按次数", "按时间"), width=8,
                          state="readonly", font=("Microsoft YaHei", 10))
        cb.pack(side="left")
        cb.bind("<<ComboboxSelected>>", lambda e: self._sync_aging_mode())
        ttk.Label(mrow, text="(按时间时下方第二格填分钟数)",
                  font=("Microsoft YaHei", 9),
                  foreground="#888").pack(side="left", padx=(6, 0))
        self.aging_host = ttk.Frame(sec2)
        self.aging_host.pack(fill="x", padx=4, pady=(4, 0))
        _btn(sec2, f"＋ 增加老化目标 (最多 {AGING_TARGET_MAX} 个)",
             self._aging_add).pack(anchor="w", padx=6, pady=4)

    def _aging_is_time(self):
        v = self.v.get("老化方式")
        return bool(v and v.get() == "按时间")

    def _calib_is_manual(self):
        v = self.v.get("校准模式")
        return bool(v and str(v.get()).startswith("手动"))

    def _auto_calib_plan(self):
        """按当前型号 + 已识别仪表算自动点位; 返回 (model, meter, plan)"""
        try:
            model = station_store.find_model(
                {"models": self.models}, self.model_picker.value())
        except Exception:
            model = None
        if not model:
            return None, "", None
        meter = ""
        try:
            app = getattr(self.master, "app", None)
            info = app._meter_info() if app is not None else None
            meter = str((info or {}).get("model") or "")
        except Exception:
            meter = ""
        return model, meter, station_store.calib_plan(model, meter)

    def _refresh_calib_auto(self):
        """自动模式: 把按量程算出的 5 个点位显示出来(只读)"""
        if not hasattr(self, "lbl_calib_auto"):
            return
        model, meter, plan = self._auto_calib_plan()
        if not model:
            self.lbl_calib_auto.configure(
                text="自动点位: 请先选择电批型号", foreground="#b3261e")
            return
        if not meter:
            # 仪表未连接: 先按型号扭矩范围给出建议点位与建议目标, 连仪表后再按量程校正
            lo = float(model.get("min_torque") or 0.0)
            hi = float(model.get("max_torque") or 0.0)
            sug = station_store.suggest_target(model)
            if hi > lo:
                pts = [round(lo + (hi - lo) * p, 4)
                       for p in station_store.CALIB_PCTS_5]
                pts_txt = " / ".join(f"{p:g}" for p in pts)
                self.lbl_calib_auto.configure(
                    text=(f"建议点位(按型号范围 {lo:g}~{hi:g} N.m): {pts_txt} N.m    "
                          f"建议目标扭矩 {sug:g} N.m；连接扭矩测试仪后按仪表量程自动校正"),
                    foreground="#1a5fb4")
            else:
                self.lbl_calib_auto.configure(
                    text=("自动点位: 型号扭矩范围未填(请到「电批型号库」补下限/上限), "
                          "或连接扭矩测试仪后按量程生成"),
                    foreground="#8a6d00")
            return
        if (plan or {}).get("error"):
            self.lbl_calib_auto.configure(
                text="自动点位: " + plan["error"] + "(可改为「手动」填点位)",
                foreground="#b3261e")
            return
        pts = " / ".join(f"{p:g}" for p in plan["points"])
        text = (f"自动点位({len(plan['points'])} 点): {pts} N.m    "
                f"[型号范围 {plan['model_lo']:g} ~ {plan['model_hi']:g} N.m, "
                f"仪表 {meter} 满量程 {plan['fs']:g} N.m, "
                f"实际取点 {plan['lo']:.4g} ~ {plan['hi']:.4g} N.m]")
        if plan.get("notes"):
            text += "\n" + "；".join(plan["notes"])
        self.lbl_calib_auto.configure(text=text, foreground="#1a5fb4")

    def _sync_calib_mode(self, clear_manual=False):
        """自动模式只显示算出的点位(不可编辑); 手动模式才显示可编辑的点位行。
        切换到手动时默认清零(不预填自动点位), 由用户自己填写校准点。"""
        if getattr(self, "_calib_syncing", False):
            return
        self._calib_syncing = True
        try:
            if self._calib_is_manual():
                if clear_manual:
                    for rec in self.calib_rows:
                        rec["var"].set("")
                self.calib_box.pack(fill="x", padx=2, before=self.calib_cset)
                self.lbl_calib_auto.pack_forget()
            else:
                self.calib_box.pack_forget()
                self.lbl_calib_auto.pack(anchor="w", padx=8, pady=(4, 2),
                                         before=self.calib_cset)
                self._refresh_calib_auto()
        except Exception:
            pass
        finally:
            self._calib_syncing = False

    def _sync_aging_mode(self):
        label = "分钟:" if self._aging_is_time() else "次数:"
        for rec in self.aging_rows:
            rec["clabel"].configure(text=label)

    def _bind_cb_wheel(self, widget=None):
        """下拉框支持滚轮切换选项(收起的状态下), 避免"滚了滑轮还停在原位"。
        返回 "break" 阻止事件继续冒泡, 页面不会跟着滚。"""
        for w in (widget or self).winfo_children():
            try:
                if (isinstance(w, ttk.Combobox)
                        and str(w.cget("state")) == "readonly"):
                    w.bind("<MouseWheel>", self._cb_wheel)
            except Exception:
                pass
            self._bind_cb_wheel(w)

    def _cb_wheel(self, event):
        w = event.widget
        try:
            vals = [str(x) for x in w.cget("values")]
        except Exception:
            vals = []
        if not vals:
            return "break"
        cur = w.get()
        try:
            i = vals.index(cur)
        except ValueError:
            i = -1
        step = -1 if event.delta > 0 else 1
        nxt = max(0, min(len(vals) - 1, i + step))
        if nxt != i:
            w.set(vals[nxt])
            try:
                w.event_generate("<<ComboboxSelected>>")
            except Exception:
                pass
        return "break"

    def _load(self, s):
        self._bind_cb_wheel()
        self.v["名称"].set(s.get("name", ""))
        self.v["型号"].set(s.get("model", ""))
        self.v["程序号"].set(str(s.get("program", 0)))
        self.v["协议"].set(s.get("protocol", "TCP"))
        self.v["IP"].set(s.get("ip", "192.168.1.123"))
        self.v["端口"].set(str(s.get("port", 502)))
        self.v["仪表单位"].set(s.get("meter_unit", "N.m"))
        self.v["COM"].set(s.get("com", "COM3"))
        self.v["波特率"].set(str(s.get("baud", 115200)))
        self.v["校验位"].set({"N": "None", "E": "Even", "O": "Odd"}.get(
            s.get("parity", "N"), "None"))
        self.v["停止位"].set("Two" if int(s.get("stopbits", 1) or 1) == 2 else "One")
        self.v["正转等待(s)"].set(f"{float(s.get('hold_s', 0.5) or 0):g}")
        self.v["反转时间(s)"].set(f"{float(s.get('auto_rev_s', 2) or 0):g}")
        self.v["拧紧超时(s)"].set(f"{float(s.get('tighten_timeout_s', 10) or 0):g}")
        self.v["精度%"].set(f"{float(s.get('tolerance_pct', 5) or 0):g}")
        self.v["校准次数"].set(str(s.get("calib_reps", 10)))
        self.v["上下限±%"].set(f"{float(s.get('calib_limit_pct', 20) or 0):g}")
        self.v["循环次数"].set(str(s.get("aging_loop_count", 1)))
        self.v["启用循环"].set(bool(s.get("aging_loop_enabled")))
        self.v["自动设上下限"].set(bool(s.get("auto_limits", True)))
        self.v["是否需要校验"].set(bool(s.get("calib_enabled", True)))
        self.v["校准模式"].set("手动(用下列点位)"
                              if str(s.get("calib_mode") or "auto") == "manual"
                              else "自动(按量程)")
        calib = station_store.parse_targets(s.get("calib_targets"))
        vals = [f"{x:g}" for x in calib]
        while len(vals) < 3:
            vals.append("")
        for val in vals:
            self._calib_add(val)
        self._sync_calib_mode()
        t_mode = s.get("aging_mode") == "time"
        self.v["老化方式"].set("按时间" if t_mode else "按次数")
        pairs = station_store.parse_target_pairs(s.get("aging_targets"))
        if not pairs:
            # 旧方案老化目标为空时给出型号量程 60% 的建议值, 次数沿用方案默认值;
            # 用户仍可自行修改, 不让空白目标把保存/开始测试卡住。
            model = station_store.find_model({"models": self.models},
                                             self.model_picker.value())
            sug = station_store.suggest_target(model)
            try:
                count = max(1, int(s.get("aging_count", 100) or 100))
            except Exception:
                count = 100
            pairs = [(sug, count)] if sug > 0 else [(0, 0)]
        for t, c in pairs:
            shown = (c / 60.0) if (t_mode and c) else c
            self._aging_add(f"{t:g}" if t else "", f"{shown:g}" if shown else "")
        self._sync_station_id()

    def _sync_station_id(self):
        """编号 = 所选电批型号在型号库里登记的「型号编号」, 自动显示不用手填。
        型号库里找不到该型号时留空(保存时会拦下并要求重新选择)。"""
        m = station_store.find_model({"models": self.models},
                                     self.model_picker.value())
        code = str((m or {}).get("code") or "").strip()
        if code:
            self.v["编号"].set(code)
        elif m:
            self.v["编号"].set(str(self.old_id or m.get("name") or ""))
        else:
            self.v["编号"].set("")

    def _collect(self):
        calib = []
        # 自动取点由型号扭矩范围和仪表量程实时生成, 不校验隐藏的手动点位;
        # 只有手动取点才逐格检查用户填写的校准目标。
        if self._calib_is_manual():
            for rec in self.calib_rows:
                txt = rec["var"].get().strip()
                if not txt:
                    continue
                try:
                    t = float(txt)
                except Exception:
                    return None, None, "校验目标不是有效数字"
                if t <= 0:
                    return None, None, "校验目标必须大于 0"
                if not any(abs(t - x) < 1e-9 for x in calib):
                    calib.append(t)
        aging = []
        mode_time = self._aging_is_time()
        unit = "分钟" if mode_time else "次数"
        for i, rec in enumerate(self.aging_rows, 1):
            tt = rec["target"].get().strip()
            cc = rec["count"].get().strip()
            if not tt and not cc:
                continue
            if not tt or not cc:
                return None, None, f"老化目标{i} 需要同时填写目标和{unit}"
            try:
                t = float(tt)
                c = float(cc) if mode_time else int(float(cc))
            except Exception:
                return None, None, f"老化目标{i} 的目标或{unit}不是有效数字"
            if not mode_time and int(c) != c:
                return None, None, f"老化目标{i} 的次数必须是整数"
            if t <= 0 or c <= 0:
                return None, None, f"老化目标{i} 的目标和{unit}必须大于 0"
            if not any(abs(t - x[0]) < 1e-9 for x in aging):
                aging.append((t, c))
        return calib, aging, None

    def _save(self):
        name = self.v["名称"].get().strip()
        if not name:
            messagebox.showwarning("提示", "名称不能为空", parent=self)
            return
        model = station_store.find_model({"models": self.models},
                                         self.model_picker.value())
        if not model:
            messagebox.showwarning(
                "提示",
                "电批型号库里没有这个型号。\n\n"
                "请在输入框下方的列表里选择已有型号;\n"
                "如果型号库还没有该型号, 请先到「电批型号库」页签添加。",
                parent=self)
            return
        # 编号跟随所选电批型号自动生成(型号编号), 不接受手工修改
        sid = str(model.get("code") or "").strip() or str(
            self.old_id or model.get("name") or "")
        self.v["编号"].set(sid)
        program = _i(self.v["程序号"], 0)
        if program < 0 or program > 15:
            messagebox.showwarning("提示", "程序号只能是 0~15", parent=self)
            return
        calib, aging, err = self._collect()
        if err:
            messagebox.showwarning("提示", err, parent=self)
            return
        if not aging:
            messagebox.showwarning("提示", "请至少填写一个老化目标", parent=self)
            return
        if (self.v["是否需要校验"].get() and self._calib_is_manual()
                and not calib):
            messagebox.showwarning("提示", "手动取点时请至少填写一个校验目标",
                                   parent=self)
            return
        for t in calib + [x[0] for x in aging]:
            if not station_store.target_in_range(model, t):
                messagebox.showwarning(
                    "超出型号扭矩范围",
                    f"型号 {model['name']} 只允许 {station_store.torque_range_text(model)}，"
                    f"目标 {t:g} N.m 超出范围。", parent=self)
                return
        calib_reps = _i(self.v["校准次数"], 10)
        if calib_reps <= 0:
            messagebox.showwarning("提示", "校准次数必须大于 0", parent=self)
            return
        parity = {"None": "N", "Even": "E", "Odd": "O"}.get(
            self.v["校验位"].get(), "N")
        aging_mode = "time" if self._aging_is_time() else "count"
        # 按时间模式界面用分钟, 落盘统一为整数秒, 兼容旧的整数次数格式
        aging_store = ([(t, int(round(c * 60))) for t, c in aging]
                       if aging_mode == "time" else aging)
        st = {
            "id": sid, "name": name,
            "model": model["name"], "program": program,
            "protocol": self.v["协议"].get() or "TCP",
            "ip": self.v["IP"].get().strip(),
            "port": _i(self.v["端口"], 502),
            "com": self.v["COM"].get().strip(),
            "baud": _i(self.v["波特率"], 115200),
            "parity": parity,
            "stopbits": 2 if self.v["停止位"].get() == "Two" else 1,
            "meter_unit": self.v["仪表单位"].get() or "N.m",
            "hold_s": _f(self.v["正转等待(s)"], 0.5),
            "auto_rev_s": _f(self.v["反转时间(s)"], 2.0),
            "tighten_timeout_s": _f(self.v["拧紧超时(s)"], 10.0),
            "tolerance_pct": _f(self.v["精度%"], 5.0),
            "calib_reps": calib_reps,
            "calib_limit_pct": _f(self.v["上下限±%"], 20.0),
            "aging_loop_enabled": bool(self.v["启用循环"].get()),
            "aging_mode": aging_mode,
            "aging_loop_count": max(1, _i(self.v["循环次数"], 1)),
            "auto_limits": bool(self.v["自动设上下限"].get()),
            "calib_enabled": bool(self.v["是否需要校验"].get()),
            "calib_mode": "manual" if self._calib_is_manual() else "auto",
            "calib_targets": ",".join(f"{t:g}" for t in calib),
            "aging_targets": station_store.format_target_pairs(aging_store),
            "target_torque": aging[0][0],
        }
        # 保存期间先隐藏本框: 密码框/提示框不会被它遮住, 校验失败再显示回来
        self.withdraw()
        if self.on_save(st, self.old_id, self.is_new) is not False:
            self.destroy()
        else:
            self.deiconify()
            self.lift()
            self.grab_set()


class ModelDialog(tk.Toplevel):
    """电批型号编辑弹窗: 与工作台编辑一样使用独立小框"""

    def __init__(self, parent, model, series_values, on_save, is_new=False):
        super().__init__(parent)
        self.title("添加电批型号" if is_new else "编辑电批型号")
        self.transient(parent.winfo_toplevel())
        self.grab_set()
        self.resizable(False, False)
        self.on_save = on_save
        self.is_new = is_new
        self.old_name = model.get("name", "")
        self.v = {}
        body = ttk.Frame(self)
        body.pack(fill="both", expand=True, padx=14, pady=12)
        font = ("Microsoft YaHei", 10)
        self._field(body, "系列", 0, 0, font)
        # 系列下拉只显示型号库里实际存在的系列(重命名/删除后立即生效),
        # 只有型号库还没有任何系列时才用内置默认系列兜底
        vals = list(dict.fromkeys([str(s).strip() for s in (series_values or [])
                                   if str(s).strip()]))
        if not vals:
            vals = list(station_store.SERIES)
        ttk.Combobox(body, textvariable=self.v["系列"], values=vals,
                     width=10, font=font).grid(
            row=0, column=1, sticky="w", padx=(0, 6), pady=5)
        self._field(body, "型号", 0, 2, font)
        ttk.Entry(body, textvariable=self.v["型号"], width=16,
                  font=font).grid(row=0, column=3, sticky="w", pady=5)
        self._field(body, "型号编号", 1, 0, font)
        ttk.Entry(body, textvariable=self.v["型号编号"], width=10,
                  font=font).grid(row=1, column=1, sticky="w",
                                  padx=(0, 6), pady=5)
        self._field(body, "转速(rpm)", 1, 2, font, key="转速")
        ttk.Entry(body, textvariable=self.v["转速"], width=10,
                  font=font).grid(row=1, column=3, sticky="w", pady=5)
        self._field(body, "最小扭矩", 2, 0, font)
        ttk.Entry(body, textvariable=self.v["最小扭矩"], width=10,
                  font=font).grid(row=2, column=1, sticky="w",
                                  padx=(0, 6), pady=5)
        self._field(body, "最大扭矩", 2, 2, font)
        ttk.Entry(body, textvariable=self.v["最大扭矩"], width=10,
                  font=font).grid(row=2, column=3, sticky="w", pady=5)
        self._field(body, "极对数", 3, 0, font)
        ttk.Entry(body, textvariable=self.v["极对数"], width=10,
                  font=font).grid(row=3, column=1, sticky="w",
                                  padx=(0, 6), pady=5)
        self._field(body, "减速比", 3, 2, font)
        ttk.Entry(body, textvariable=self.v["减速比"], width=10,
                  font=font).grid(row=3, column=3, sticky="w", pady=5)
        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=14, pady=(0, 12))
        ttk.Button(bar, text="保存", command=self._save,
                   style="Dlg.TButton").pack(side="right", padx=6)
        ttk.Button(bar, text="取消", command=self.destroy,
                   style="Dlg.TButton").pack(side="right")
        self.v["系列"].set(model.get("series", ""))
        self.v["型号"].set(model.get("name", ""))
        self.v["型号编号"].set(model.get("code", ""))
        self.v["转速"].set(str(model.get("speed", 0)))
        self.v["最小扭矩"].set(f"{float(model.get('min_torque', 0.4) or 0):g}")
        self.v["最大扭矩"].set(f"{float(model.get('max_torque', 1.0) or 0):g}")
        self.v["极对数"].set(str(model.get("pole_pairs", 2)))
        self.v["减速比"].set(f"{float(model.get('gear_ratio', 1) or 0):g}")
        self.update_idletasks()
        top = parent.winfo_toplevel()
        # 按内容所需宽高开框, 避免左右两侧标签被裁切
        w = max(620, self.winfo_reqwidth() + 24)
        h = max(300, self.winfo_reqheight() + 12)
        w = min(w, self.winfo_screenwidth() - 80)
        h = min(h, self.winfo_screenheight() - 80)
        px = top.winfo_rootx() + max(0, (top.winfo_width() - w) // 2)
        py = top.winfo_rooty() + max(0, (top.winfo_height() - h) // 2)
        self.geometry("%dx%d+%d+%d" % (w, h, px, py))

    def _field(self, parent, text, r, c, font, key=None):
        """标签放在输入框左侧同一行的 col c 上(c=0 左栏, c=2 右栏)"""
        ttk.Label(parent, text=text + ":", font=font).grid(
            row=r, column=c, sticky="e",
            padx=(18, 6) if c else (0, 6), pady=5)
        self.v[key or text] = tk.StringVar()

    def _save(self):
        series = self.v["系列"].get().strip().upper()
        name = self.v["型号"].get().strip()
        if not re.match(r"^[A-Z]{1,4}$", series or ""):
            messagebox.showwarning("提示", "系列只能是 1~4 个英文字母", parent=self)
            return
        if not name:
            messagebox.showwarning("提示", "请填写型号名称", parent=self)
            return
        lo = _f(self.v["最小扭矩"], 0.0)
        hi = _f(self.v["最大扭矩"], 0.0)
        if lo <= 0 or hi <= 0 or lo >= hi:
            messagebox.showwarning("提示", "扭矩范围无效: 需满足 0 < 最小 < 最大",
                                   parent=self)
            return
        code = self.v["型号编号"].get().strip().upper()
        if code and code[0] in ("L", "M"):
            n = station_store.code_num(code)
            if n != float("inf"):
                code = str(int(n))
        m = {
            "series": series, "name": name, "code": code,
            "min_torque": lo, "max_torque": hi,
            "speed": _i(self.v["转速"], 0),
            "pole_pairs": _i(self.v["极对数"], 2),
            "gear_ratio": _f(self.v["减速比"], 1.0),
        }
        # 保存期间先隐藏本框: 密码框/提示框不会被它遮住, 校验失败再显示回来
        self.withdraw()
        if self.on_save(m, self.old_name, self.is_new) is not False:
            self.destroy()
        else:
            self.deiconify()
            self.lift()
            self.grab_set()


class SeriesDialog(tk.Toplevel):
    """系列管理弹窗: 添加 / 重命名 / 删除系列 (同样使用小框风格)"""

    def __init__(self, parent, series, count_of, on_add, on_rename, on_delete):
        super().__init__(parent)
        self.title("系列管理")
        self.transient(parent.winfo_toplevel())
        self.grab_set()
        self.resizable(False, False)
        self._series = series          # 返回当前系列列表的函数
        self._count_of = count_of      # 系列 -> 型号数量
        self._on_add = on_add
        self._on_rename = on_rename
        self._on_delete = on_delete
        font = ("Microsoft YaHei", 10)
        body = ttk.Frame(self)
        body.pack(fill="both", expand=True, padx=14, pady=12)
        ttk.Label(body, text="系列清单 (双击可重命名):", font=font).pack(anchor="w")
        wrap = ttk.Frame(body)
        wrap.pack(fill="both", expand=True, pady=(4, 10))
        self.lb = tk.Listbox(wrap, height=8, width=36, font=font,
                             activestyle="none", exportselection=False)
        vsb = ttk.Scrollbar(wrap, orient="vertical", command=self.lb.yview)
        self.lb.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        self.lb.pack(side="left", fill="both", expand=True)
        self.lb.bind("<Double-Button-1>", lambda e: self._rename())
        ttk.Label(body, text="删除系列前需先清空该系列下的型号",
                  font=("Microsoft YaHei", 9), foreground="#888").pack(anchor="w")
        bar = ttk.Frame(body)
        bar.pack(fill="x", pady=(8, 0))
        for text, cmd in (("添加", self._add), ("重命名", self._rename),
                          ("删除", self._delete)):
            ttk.Button(bar, text=text, command=cmd).pack(side="left", padx=(0, 6))
        ttk.Button(bar, text="关闭", command=self.destroy).pack(side="right")
        self.refresh()
        self.update_idletasks()
        top = parent.winfo_toplevel()
        w = max(360, self.winfo_reqwidth())
        h = max(280, self.winfo_reqheight())
        px = top.winfo_rootx() + max(0, (top.winfo_width() - w) // 2)
        py = top.winfo_rooty() + max(0, (top.winfo_height() - h) // 2)
        self.geometry("%dx%d+%d+%d" % (w, h, px, py))

    def refresh(self):
        self.lb.delete(0, "end")
        self._names = []
        for s in self._series():
            if s == "全部":
                continue
            self._names.append(s)
            self.lb.insert("end", f"{s}    ({self._count_of(s)} 个型号)")

    def _selected(self):
        sel = self.lb.curselection()
        if not sel:
            messagebox.showinfo("提示", "请先在列表中选择一个系列",
                                parent=_app_root(self))
            return ""
        return self._names[sel[0]]

    def _run(self, work):
        """操作期间隐藏本框, 密码框/输入框/提示框都不会被它遮挡, 结束后恢复显示"""
        self.withdraw()
        try:
            work()
        finally:
            try:
                self.deiconify()
                self.lift()
                self.grab_set()
                self.refresh()
            except Exception:
                pass

    def _add(self):
        def work():
            name = simpledialog.askstring("添加系列", "请输入系列名称 (如 BP):",
                                          parent=_app_root(self))
            if name:
                self._on_add(name)
        self._run(work)

    def _rename(self):
        def work():
            old = self._selected()
            if not old:
                return
            name = simpledialog.askstring("重命名系列",
                                          f"把系列 {old} 改为:",
                                          initialvalue=old,
                                          parent=_app_root(self))
            if name:
                self._on_rename(old, name)
        self._run(work)

    def _delete(self):
        def work():
            old = self._selected()
            if not old:
                return
            self._on_delete(old)
        self._run(work)


class StationTab(ttk.Frame):
    def __init__(self, parent, app, notebook=None):
        super().__init__(parent)
        self.app = app
        self.data = app.station_data
        self.path = app.station_path
        self._ext_nb = notebook      # 传入主 Notebook 时, 两个页面直接作为同级页签
        self._build()
        self._refresh_models()
        self._refresh_stations()

    # ---- 界面 ----
    def _build(self):
        body = ttk.Frame(self)
        body.pack(fill="both", expand=True, padx=6, pady=6)
        if self._ext_nb is not None:
            nb = self._ext_nb
        else:
            nb = ttk.Notebook(body)
            nb.pack(fill="both", expand=True)
        right = ttk.Frame(nb)
        nb.add(right, text="    测试方案管理    ")
        left = ttk.Frame(nb)
        nb.add(left, text="    电批型号库    ")
        self.page_station, self.page_model = right, left

        self.tree_model = ttk.Treeview(left, columns=("code", "range", "poles", "ratio", "speed"),
                                       show="tree headings", height=11)
        self.tree_model.heading("#0", text="型号 / 系列")
        self.tree_model.column("#0", width=160)
        self.tree_model.heading("code", text="编号")
        self.tree_model.column("code", width=48, anchor="center")
        self.tree_model.heading("range", text="扭矩范围")
        self.tree_model.column("range", width=100, anchor="center")
        self.tree_model.heading("poles", text="极对数")
        self.tree_model.column("poles", width=58, anchor="center")
        self.tree_model.heading("ratio", text="减速比")
        self.tree_model.column("ratio", width=62, anchor="center")
        self.tree_model.heading("speed", text="转速(rpm)")
        self.tree_model.column("speed", width=72, anchor="center")
        self.tree_model.pack(fill="both", expand=True, padx=4, pady=4)
        self.tree_model.bind("<<TreeviewSelect>>", lambda e: self._model_selected())
        self.tree_model.bind("<ButtonRelease-1>", self._model_click, add="+")
        # 系列节点可按住拖动排序
        self.tree_model.bind("<ButtonPress-1>", self._model_drag_start, add="+")
        self.tree_model.bind("<B1-Motion>", self._model_drag_motion, add="+")
        self.tree_model.bind("<ButtonRelease-1>", self._model_drag_end, add="+")

        mf = ttk.Frame(left)
        mf.pack(fill="x", padx=4, pady=2)
        self.mv = {}
        ttk.Label(mf, text="系列:").grid(row=0, column=0, sticky="e", padx=3, pady=2)
        self.mv["series"] = tk.StringVar(value="AF")
        self.cb_series = ttk.Combobox(mf, textvariable=self.mv["series"],
                                      values=list(station_store.SERIES), width=8)
        self.cb_series.grid(row=0, column=1, sticky="w", padx=3)
        ttk.Label(mf, text="型号:").grid(row=0, column=2, sticky="e", padx=3)
        self.mv["name"] = tk.StringVar()
        ttk.Entry(mf, textvariable=self.mv["name"], width=16).grid(
            row=0, column=3, sticky="w", padx=3)
        ttk.Label(mf, text="最小扭矩:").grid(row=1, column=0, sticky="e", padx=3, pady=2)
        self.mv["min_torque"] = tk.StringVar()
        ttk.Entry(mf, textvariable=self.mv["min_torque"], width=8).grid(
            row=1, column=1, sticky="w", padx=3)
        ttk.Label(mf, text="最大扭矩:").grid(row=1, column=2, sticky="e", padx=3)
        self.mv["max_torque"] = tk.StringVar()
        ttk.Entry(mf, textvariable=self.mv["max_torque"], width=8).grid(
            row=1, column=3, sticky="w", padx=3)
        ttk.Label(mf, text="转速:").grid(row=2, column=0, sticky="e", padx=3, pady=2)
        self.mv["speed"] = tk.StringVar()
        ttk.Entry(mf, textvariable=self.mv["speed"], width=8).grid(
            row=2, column=1, sticky="w", padx=3)
        ttk.Label(mf, text="极对数:").grid(row=2, column=2, sticky="e", padx=3)
        self.mv["pole_pairs"] = tk.StringVar()
        ttk.Entry(mf, textvariable=self.mv["pole_pairs"], width=8).grid(
            row=2, column=3, sticky="w", padx=3)
        ttk.Label(mf, text="减速比:").grid(row=3, column=0, sticky="e", padx=3, pady=2)
        self.mv["gear_ratio"] = tk.StringVar()
        ttk.Entry(mf, textvariable=self.mv["gear_ratio"], width=8).grid(
            row=3, column=1, sticky="w", padx=3)
        ttk.Label(mf, text="型号编号:").grid(row=3, column=2, sticky="e", padx=3)
        self.mv["code"] = tk.StringVar()
        ttk.Entry(mf, textvariable=self.mv["code"], width=8).grid(
            row=3, column=3, sticky="w", padx=3)
        mb = ttk.Frame(left)
        mb.pack(fill="x", padx=4, pady=4)
        for _t, _c in (("新增型号", self._model_new), ("保存型号", self._model_save),
                       ("删除型号", self._model_delete), ("新增系列", self._series_add),
                       ("清空型号库", self._models_reset)):
            _btn(mb, _t, _c).pack(side="left", padx=2)
        ttk.Label(left, text="新增/保存/删除型号、新增系列、清空型号库均需管理员密码",
                  foreground="#888").pack(anchor="w", padx=6, pady=(0, 4))

        # 新版电批型号库: 隐藏旧的树 + 内联表单, 改用表格 + 弹窗编辑
        for w in list(left.winfo_children()):
            w.pack_forget()
        self._build_model_admin(left)

        # 站台
        scols = ("name", "proto", "addr", "model", "calib", "aging", "program")
        sheads = ("站台", "协议", "通讯地址", "型号", "校准目标",
                  "老化目标(目标:次数)", "程序号")
        swidths = (85, 45, 135, 95, 105, 150, 50)
        self.tree_st = ttk.Treeview(right, columns=scols, show="headings", height=8)
        for c, h, w in zip(scols, sheads, swidths):
            self.tree_st.heading(c, text=h)
            self.tree_st.column(c, width=w, anchor="center")
        self.tree_st.pack(fill="both", expand=True, padx=4, pady=4)
        self.tree_st.bind("<<TreeviewSelect>>", lambda e: self._station_selected())

        form = ttk.Frame(right)
        form.pack(fill="x", padx=4, pady=4)
        self.sv = {}

        def _lab(parent, text, r, c):
            ttk.Label(parent, text=text).grid(row=r, column=c, sticky="e",
                                             padx=4, pady=3)

        def _ent(parent, key, r, c, w=12, span=1):
            v = tk.StringVar()
            self.sv[key] = v
            ttk.Entry(parent, textvariable=v, width=w).grid(
                row=r, column=c, columnspan=span, sticky="w", padx=4)
            return v

        def _cb(parent, key, r, c, values, w=12):
            v = tk.StringVar()
            self.sv[key] = v
            ttk.Combobox(parent, textvariable=v, width=w, values=values,
                         state="readonly").grid(row=r, column=c, sticky="w", padx=4)
            return v

        form.columnconfigure(0, weight=3)
        form.columnconfigure(1, weight=2)
        autof = ttk.LabelFrame(form, text="自动化参数")
        autof.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        comm = ttk.LabelFrame(form, text="站台与通讯")
        comm.grid(row=0, column=1, sticky="nsew")

        # 站台与通讯
        _lab(comm, "名称:", 0, 0)
        _ent(comm, "name", 0, 1, 18)
        _lab(comm, "型号:", 0, 2)
        self.sv["model"] = tk.StringVar()
        # 型号直接输入(前几位字母/片段), 下方列表点击写入, 不用翻下拉框
        self.model_picker = ModelPicker(comm, self.sv["model"],
                                        self.data.get("models") or [],
                                        width=18, rows=6)
        self.model_picker.entry.grid(row=0, column=3, sticky="w", padx=4)
        _lab(comm, "协议:", 1, 0)
        _cb(comm, "protocol", 1, 1, ("TCP", "RTU"), 8)
        _lab(comm, "IP:", 1, 2)
        _ent(comm, "ip", 1, 3, 18)
        _lab(comm, "端口:", 2, 0)
        _ent(comm, "port", 2, 1, 8)
        _lab(comm, "站号:", 2, 2)
        _ent(comm, "slave", 2, 3, 6)
        _lab(comm, "COM:", 3, 0)
        _ent(comm, "com", 3, 1, 14)
        _lab(comm, "波特率:", 3, 2)
        _cb(comm, "baud", 3, 3, ("9600", "19200", "38400", "57600", "115200"), 12)
        _lab(comm, "校验:", 4, 0)
        _cb(comm, "parity", 4, 1, ("N", "E", "O"), 5)
        _lab(comm, "停止位:", 4, 2)
        _cb(comm, "stopbits", 4, 3, ("1", "2"), 5)
        _lab(comm, "程序号(0-15):", 5, 0)
        _ent(comm, "program", 5, 1, 7)
        _lab(comm, "仪表单位:", 5, 2)
        _cb(comm, "meter_unit", 5, 3, ("N.m", "kgf.cm", "lbf.in"), 10)

        # 自动化参数: 校准目标与老化目标分开, 支持多个目标一次跑完
        targets_row = ttk.Frame(autof)
        targets_row.pack(fill="both", expand=True, padx=2, pady=(2, 0))
        calib_box = ttk.LabelFrame(
            targets_row, text="扭矩校准目标 (可增删, 留空忽略)")
        calib_box.pack(fill="x", padx=2, pady=(0, 2))
        self.calib_rows = []
        self.calib_host = self._make_scroll_host(calib_box, 88)
        _btn(calib_box, "＋ 添加校准目标", self._calib_add_row).pack(
            anchor="w", padx=4, pady=(2, 2))
        cset = ttk.Frame(calib_box)
        cset.pack(fill="x", padx=2, pady=(0, 2))
        ttk.Label(cset, text="校准次数:").pack(side="left", padx=(2, 2))
        self.sv["calib_reps"] = tk.StringVar()
        ttk.Entry(cset, textvariable=self.sv["calib_reps"], width=6).pack(side="left")
        ttk.Label(cset, text="上下限±%:").pack(side="left", padx=(8, 2))
        self.sv["calib_limit_pct"] = tk.StringVar()
        ttk.Entry(cset, textvariable=self.sv["calib_limit_pct"], width=6).pack(side="left")

        aging_box = ttk.LabelFrame(
            targets_row, text="老化测试目标 (目标 + 次数, 可增删)")
        aging_box.pack(fill="x", padx=2, pady=(0, 2))
        self.aging_rows = []
        self.aging_host = self._make_scroll_host(aging_box, 170)
        _btn(aging_box, "＋ 添加老化目标", self._aging_add_row).pack(
            anchor="w", padx=4, pady=(2, 2))
        aset = ttk.Frame(aging_box)
        aset.pack(fill="x", padx=2, pady=(0, 2))
        ttk.Label(aset, text="精度%:").pack(side="left", padx=(2, 2))
        self.sv["tolerance_pct"] = tk.StringVar()
        ttk.Entry(aset, textvariable=self.sv["tolerance_pct"], width=6).pack(side="left")
        ttk.Label(aset, text="循环次数:").pack(side="left", padx=(8, 2))
        self.sv["aging_loop_count"] = tk.StringVar()
        ttk.Entry(aset, textvariable=self.sv["aging_loop_count"], width=6).pack(side="left")
        self.sv["aging_loop_enabled"] = tk.BooleanVar(value=False)
        ttk.Checkbutton(aset, text="启用循环",
                        variable=self.sv["aging_loop_enabled"]).pack(
            side="left", padx=(8, 0))
        # 先给出默认的空目标行, 未选择站台时也能直接录入
        self._set_calib_values([])
        self._set_aging_values([])

        timing = ttk.Frame(autof)
        timing.pack(fill="x", padx=4, pady=(2, 4))
        for _t, _k, _w in (("拧紧超时(s):", "tighten_timeout_s", 5),
                           ("OK后等待(s):", "hold_s", 5),
                           ("反转时间(s):", "auto_rev_s", 5)):
            ttk.Label(timing, text=_t).pack(side="left")
            self.sv[_k] = tk.StringVar()
            ttk.Entry(timing, textvariable=self.sv[_k], width=_w).pack(
                side="left", padx=(2, 8))
        self.sv["auto_limits"] = tk.BooleanVar(value=True)
        ttk.Checkbutton(timing, text="自动设控制器上下限",
                        variable=self.sv["auto_limits"]).pack(side="left", padx=(4, 0))

        ttk.Label(right, text="校准目标与老化目标均可增删(留空忽略), 点开始后按目标顺序逐个测试; "
                              "老化目标需同时填目标和次数(最多可选 "
                              f"{AGING_TARGET_MAX} 个); 精度%用于老化判定和控制器上下限; "
                              "校准上下限±%默认20%。",
                  foreground="#888", wraplength=980).pack(anchor="w", padx=8)
        ttk.Label(right, text="转速以控制器当前程序为准, 在「自动化」页读取/修改; "
                              "流程: 先校准(可关闭)并写入补偿 → 正转OK → 等待 → 反转; "
                              "勾选「启用循环」后整套老化参数重复设定轮数。",
                  foreground="#888", wraplength=980).pack(anchor="w", padx=8)

        sb = ttk.Frame(right)
        sb.pack(fill="x", padx=4, pady=4)
        for _t, _c in (("新增站台", self._station_new), ("保存站台", self._station_save),
                       ("删除站台", self._station_delete)):
            _btn(sb, _t, _c).pack(side="left", padx=2)
        ttk.Label(sb, text="保存后自动写入 stations.json", foreground="#888").pack(
            side="left", padx=10)

        # 新版「测试方案管理」: 旧站台列表与内联表单不再显示, 改用表格 + 弹窗编辑
        for w in list(right.winfo_children()):
            w.pack_forget()
        self._build_station_admin(right)

    # ---- 电批型号库 ----
    def _build_model_admin(self, parent):
        head = ttk.Frame(parent)
        head.pack(fill="x", padx=8, pady=(6, 2))
        ttk.Label(head, text="电批型号库",
                  font=("Microsoft YaHei", 14, "bold")).pack(side="left")
        _btn(head, "＋ 添加型号", self._model_add).pack(side="right")
        _btn(head, "系列管理", self._series_manage).pack(side="right", padx=(0, 4))
        ttk.Label(parent, text="点「编辑」可修改型号参数; 新增/保存/删除型号需管理员密码。",
                  font=("Microsoft YaHei", 10),
                  foreground="#888").pack(anchor="w", padx=10, pady=(0, 4))
        # 筛选栏: 系列(含「全部」) + 关键词查询
        fbar = ttk.Frame(parent)
        fbar.pack(fill="x", padx=10, pady=(0, 6))
        f10 = ("Microsoft YaHei", 10)
        ttk.Label(fbar, text="系列:", font=f10).pack(side="left")
        self.md_series = tk.StringVar(value="全部")
        self.md_series_cb = ttk.Combobox(fbar, textvariable=self.md_series,
                                         width=10, state="readonly", font=f10,
                                         values=["全部"])
        self.md_series_cb.pack(side="left", padx=(4, 14))
        self.md_series_cb.bind("<<ComboboxSelected>>",
                               lambda e: self._refresh_model_admin())
        ttk.Label(fbar, text="关键词:", font=f10).pack(side="left")
        self.md_kw = tk.StringVar()
        kw_ent = ttk.Entry(fbar, textvariable=self.md_kw, width=18, font=f10)
        kw_ent.pack(side="left", padx=(4, 6))
        kw_ent.bind("<Return>", lambda e: self._refresh_model_admin())
        _btn(fbar, "查询", self._refresh_model_admin).pack(side="left")
        _btn(fbar, "重置", self._md_reset_filter).pack(side="left", padx=(4, 0))
        self.md_count = ttk.Label(fbar, text="", font=f10, foreground="#666")
        self.md_count.pack(side="right")
        box = ttk.Frame(parent)
        box.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        box.columnconfigure(0, weight=1)
        box.rowconfigure(1, weight=1)
        bg = ttk.Style().lookup("TFrame", "background") or "#f0f0f0"
        # 表头固定在滚动区上方, 只有数据行滚动
        self.md_head = ttk.Frame(box)
        self.md_head.grid(row=0, column=0, sticky="ew")
        ttk.Frame(box, width=18).grid(row=0, column=1, sticky="ns")
        self.md_canvas = tk.Canvas(box, highlightthickness=0, bd=0, bg=bg)
        self.md_vsb = ttk.Scrollbar(box, orient="vertical",
                                    command=self.md_canvas.yview)
        self.md_canvas.configure(yscrollcommand=self.md_vsb.set)
        self.md_canvas.grid(row=1, column=0, sticky="nsew")
        self.md_vsb.grid(row=1, column=1, sticky="ns")
        self.md_inner = ttk.Frame(self.md_canvas)
        win = self.md_canvas.create_window((0, 0), window=self.md_inner,
                                           anchor="nw")
        self.md_inner.bind("<Configure>",
                           lambda e: self.after_idle(self._update_md_scroll))
        self.md_canvas.bind(
            "<Configure>",
            lambda e: (self.md_canvas.itemconfigure(win, width=e.width),
                       self.after_idle(self._fit_md_cols),
                       self.after_idle(self._update_md_scroll)))
        self.md_canvas.bind(
            "<MouseWheel>",
            lambda e: self.md_canvas.yview_scroll(int(-e.delta / 120), "units"))
        self._md_cols = (("系列", 85), ("型号", 165), ("型号编号", 95),
                         ("扭矩范围", 130), ("极对数", 85), ("精度%", 80),
                         ("减速比", 85), ("转速(rpm)", 105), ("操作", 145))
        self._md_base = [w for _t, w in self._md_cols]

    @staticmethod
    def _col_requests(inner, ncols):
        """每列内容实际需要的最小像素宽度(含左右 padx), 防止内容把列撑宽导致表头错位"""
        req = [0] * ncols
        for child in inner.winfo_children():
            info = child.grid_info()
            try:
                c = int(info.get("column", 0))
                span = int(info.get("columnspan", 1))
            except Exception:
                continue
            if span != 1 or not 0 <= c < ncols:
                continue
            req[c] = max(req[c], child.winfo_reqwidth() + 4)
        return req

    def _fit_cols(self, head, inner, canvas, bases):
        """表头与数据使用同一组像素宽度: 取「基准宽度」与「内容需求」的较大值,
        再等比放大铺满可用宽度。"""
        if canvas is None or not canvas.winfo_exists():
            return
        avail = max(1, canvas.winfo_width())
        req = self._col_requests(inner, len(bases))
        for i, r in enumerate(self._col_requests(head, len(bases))):
            req[i] = max(req[i], r)
        widths = [max(b, r) for b, r in zip(bases, req)]
        total = sum(widths) or 1
        if avail > total:
            scaled = [max(w, int(round(w * avail / total))) for w in widths]
            scaled[-1] += avail - sum(scaled)
            widths = scaled
        for c, w in enumerate(widths):
            head.columnconfigure(c, minsize=w, weight=0)
            inner.columnconfigure(c, minsize=w, weight=0)

    def _fit_md_cols(self):
        """型号库表格: 表头与数据列宽一致"""
        self._fit_cols(self.md_head, self.md_inner, self.md_canvas, self._md_base)

    def _update_md_scroll(self):
        """只有数据超出可视高度时才显示滚动条, 否则隐藏并回到顶部"""
        if not hasattr(self, "md_canvas") or not self.md_canvas.winfo_exists():
            return
        self.md_inner.update_idletasks()
        need = self.md_inner.winfo_reqheight() > max(1, self.md_canvas.winfo_height())
        if need:
            self.md_vsb.grid()
        else:
            self.md_vsb.grid_remove()
            self.md_canvas.yview_moveto(0)
        self.md_canvas.configure(scrollregion=self.md_canvas.bbox("all"))

    def _md_series_values(self):
        vals = ["全部"]
        for s in (self.data.get("series") or []):
            if s and s not in vals:
                vals.append(s)
        for m in (self.data.get("models") or []):
            s = m.get("series") or ""
            if s and s not in vals:
                vals.append(s)
        return vals

    def _refresh_md_series(self):
        """让系列下拉始终包含「全部」与当前全部系列"""
        if not hasattr(self, "md_series_cb"):
            return
        vals = self._md_series_values()
        self.md_series_cb["values"] = vals
        if self.md_series.get() not in vals:
            self.md_series.set("全部")

    def _md_filtered_models(self):
        """按系列筛选 + 关键词(型号/编号/系列, 不分大小写)过滤型号"""
        models = station_store.sort_models(self.data.get("models") or [])
        series = self.md_series.get() if hasattr(self, "md_series") else "全部"
        if series and series != "全部":
            models = [m for m in models if (m.get("series") or "") == series]
        kw = (self.md_kw.get() if hasattr(self, "md_kw") else "").strip().lower()
        if kw:
            models = [m for m in models
                      if kw in str(m.get("name") or "").lower()
                      or kw in str(m.get("code") or "").lower()
                      or kw in str(m.get("series") or "").lower()]
        return models

    def _md_reset_filter(self):
        if hasattr(self, "md_series"):
            self.md_series.set("全部")
        if hasattr(self, "md_kw"):
            self.md_kw.set("")
        self._refresh_model_admin()

    def _refresh_model_admin(self):
        head = getattr(self, "md_head", None)
        inner = getattr(self, "md_inner", None)
        if head is None or inner is None:
            return
        self._refresh_md_series()
        for w in list(head.winfo_children()):
            w.destroy()
        for w in list(inner.winfo_children()):
            w.destroy()
        f_head = ("Microsoft YaHei", 12, "bold")
        f_body = ("Microsoft YaHei", 11)
        for c, (text, _w) in enumerate(self._md_cols):
            ttk.Label(head, text=text, anchor="center", justify="center",
                      font=f_head).grid(
                row=0, column=c, sticky="ew", padx=2, pady=6)
        ttk.Separator(head, orient="horizontal").grid(
            row=1, column=0, columnspan=len(self._md_cols), sticky="ew")
        models = self._md_filtered_models()
        total = len(self.data.get("models") or [])
        if hasattr(self, "md_count"):
            if total and (self.md_series.get() != "全部" or
                          (self.md_kw.get() or "").strip()):
                self.md_count.configure(text=f"筛选出 {len(models)} 条 / 共 {total} 条")
            else:
                self.md_count.configure(text=f"共 {total} 条")
        if not models:
            if total:
                tip = "没有符合条件的型号, 请调整系列或关键词"
            else:
                tip = "暂无型号, 点右上角「＋ 添加型号」"
            ttk.Label(inner, text=tip, font=f_body, foreground="#888").grid(
                row=0, column=0, columnspan=len(self._md_cols), pady=30)
            self.after_idle(self._fit_md_cols)
            self.after_idle(self._update_md_scroll)
            return
        r = 0
        for m in models:
            pp = int(m.get("pole_pairs") or 0)
            gr = float(m.get("gear_ratio") or 0)
            sp = int(m.get("speed") or 0)
            poles_text = f"{pp}对" if pp else "/"
            acc = station_store.model_accuracy_pct(m)
            acc_text = f"{acc:g}%"
            if gr <= 0:
                ratio_text = "/"
            elif abs(gr - 1.0) < 1e-9:
                ratio_text = "无"
            else:
                ratio_text = f"{gr:g}"
            vals = (m.get("series", ""), m.get("name", ""),
                    str(m.get("code") or "-"),
                    f"{m['min_torque']:g}~{m['max_torque']:g}",
                    poles_text, acc_text, ratio_text, str(sp) if sp else "/")
            for c, val in enumerate(vals):
                ttk.Label(inner, text=str(val), anchor="center",
                          justify="center", font=f_body).grid(
                    row=r, column=c, sticky="ew", padx=2, pady=6)
            op = ttk.Frame(inner)
            op.grid(row=r, column=len(vals), padx=2)
            _btn(op, "编辑", lambda x=m: self._model_dialog(x)).pack(
                side="left", padx=(0, 4))
            _btn(op, "删除", lambda x=m: self._model_delete_admin(x["name"])).pack(
                side="left")
            ttk.Separator(inner, orient="horizontal").grid(
                row=r + 1, column=0, columnspan=len(self._md_cols), sticky="ew")
            r += 2
        self.after_idle(self._fit_md_cols)
        self.after_idle(self._update_md_scroll)

    def _model_add(self):
        series = self.data.get("series") or list(station_store.SERIES)
        m = station_store.normalize_model({
            "series": series[0] if series else "AF",
            "name": "", "code": "", "min_torque": 0.4, "max_torque": 1.0,
            "speed": 0, "pole_pairs": 2, "gear_ratio": 1,
        })
        self._model_dialog(m, True)

    def _model_dialog(self, model, is_new=False):
        ModelDialog(self, dict(model), self.data.get("series"),
                    self._model_apply, is_new)

    def _model_apply(self, m, old_name, is_new):
        name = str(m.get("name") or "").strip()
        if not name:
            messagebox.showwarning("提示", "请填写型号名称", parent=self)
            return False
        for x in self.data["models"]:
            if x["name"] == name and x["name"] != old_name:
                messagebox.showwarning(
                    "提示", f"型号 {name} 已存在，请换一个名称", parent=self)
                return False
        if not ask_admin(self, f"保存型号 {name}"):
            return False
        target = None
        if not is_new:
            target = station_store.find_model(self.data, old_name)
        if target is None:
            target = {}
            self.data["models"].append(target)
        target.update(m)
        # 改名时同步站台绑定的型号名
        if old_name and old_name != name:
            for st in self.data["stations"]:
                if st.get("model") == old_name:
                    st["model"] = name
        series = self.data.setdefault("series", list(station_store.SERIES))
        if m.get("series") and m["series"] not in series:
            series.append(m["series"])
        if not self._save():
            return False
        self._refresh_models()
        self.app._append_log(f"型号已保存: {name} ({m.get('series', '')})")
        return True

    def _model_delete_admin(self, name):
        used = [s["name"] for s in self.data["stations"] if s.get("model") == name]
        if used:
            messagebox.showwarning(
                "无法删除", f"型号 {name} 已被工作台使用: {', '.join(used)}",
                parent=self)
            return
        if not messagebox.askyesno("确认", f"删除型号 {name} ?", parent=self):
            return
        if not ask_admin(self, f"删除型号 {name}"):
            return
        self.data["models"] = [m for m in self.data["models"]
                               if m["name"] != name]
        if not self._save():
            return
        self._refresh_models()
        self.app._append_log(f"型号已删除: {name}")

    # ---- 系列管理 ----
    def _series_manage(self):
        SeriesDialog(self, self._md_series_values, self._series_model_count,
                     self._series_create, self._series_rename,
                     self._series_delete)

    def _series_model_count(self, series):
        return len([m for m in (self.data.get("models") or [])
                    if (m.get("series") or "") == series])

    def _series_exists(self, name):
        names = [str(s).strip().upper() for s in (self.data.get("series") or [])]
        names += [str(m.get("series") or "").strip().upper()
                  for m in (self.data.get("models") or [])]
        return name in names

    def _series_create(self, name):
        name = (name or "").strip().upper()
        if not re.match(r"^[A-Z]{1,4}$", name or ""):
            messagebox.showwarning("提示", "系列名称只能是 1~4 个英文字母",
                                   parent=self)
            return False
        if self._series_exists(name):
            messagebox.showwarning("提示", f"系列 {name} 已存在", parent=self)
            return False
        if not ask_admin(self, f"新增系列 {name}"):
            return False
        series = self.data.setdefault("series", list(station_store.SERIES))
        series.append(name)
        if not self._save():
            return False
        self.app._append_log(f"已新增系列 {name}")
        return True

    def _series_rename(self, old, new):
        new = (new or "").strip().upper()
        if not re.match(r"^[A-Z]{1,4}$", new or ""):
            messagebox.showwarning("提示", "系列名称只能是 1~4 个英文字母",
                                   parent=self)
            return False
        if new == old:
            return False
        if self._series_exists(new):
            messagebox.showwarning("提示", f"系列 {new} 已存在", parent=self)
            return False
        if not ask_admin(self, f"重命名系列 {old} → {new}"):
            return False
        series = self.data.setdefault("series", list(station_store.SERIES))
        self.data["series"] = [new if s == old else s for s in series]
        for m in self.data.get("models") or []:
            if (m.get("series") or "") == old:
                m["series"] = new
        # 保存前先把筛选切到新系列, 刷新后仍停在该系列
        if hasattr(self, "md_series") and self.md_series.get() == old:
            self.md_series.set(new)
        if not self._save():
            return False
        self.app._append_log(f"系列已重命名: {old} → {new}")
        return True

    def _series_delete(self, name):
        cnt = self._series_model_count(name)
        if cnt:
            messagebox.showwarning(
                "无法删除",
                f"系列 {name} 下还有 {cnt} 个型号, 请先删除这些型号或把它们改到其他系列",
                parent=self)
            return False
        if not messagebox.askyesno("确认", f"删除系列 {name} ?", parent=self):
            return False
        if not ask_admin(self, f"删除系列 {name}"):
            return False
        self.data["series"] = [s for s in (self.data.get("series") or [])
                               if s != name]
        if hasattr(self, "md_series") and self.md_series.get() == name:
            self.md_series.set("全部")
        if not self._save():
            return False
        self.app._append_log(f"系列已删除: {name}")
        return True

    # ---- 测试方案管理 ----
    def _build_station_admin(self, parent):
        head = ttk.Frame(parent)
        head.pack(fill="x", padx=8, pady=(6, 2))
        ttk.Label(head, text="测试方案管理",
                  font=("Microsoft YaHei", 14, "bold")).pack(side="left")
        _btn(head, "＋ 添加", self._station_add).pack(side="right")
        ttk.Label(parent, text="点「编辑」可修改通讯参数与校验/老化目标; "
                              "目标较多时在弹窗内滚动查看。",
                  font=("Microsoft YaHei", 10),
                  foreground="#888").pack(anchor="w", padx=10, pady=(0, 4))
        box = ttk.Frame(parent)
        box.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        box.columnconfigure(0, weight=1)
        box.rowconfigure(1, weight=1)
        bg = ttk.Style().lookup("TFrame", "background") or "#f0f0f0"
        # 表头固定在滚动区上方, 只有数据行滚动
        self.st_head = ttk.Frame(box)
        self.st_head.grid(row=0, column=0, sticky="ew")
        ttk.Frame(box, width=18).grid(row=0, column=1, sticky="ns")
        self.st_canvas = tk.Canvas(box, highlightthickness=0, bd=0, bg=bg)
        self.st_vsb = ttk.Scrollbar(box, orient="vertical",
                                    command=self.st_canvas.yview)
        self.st_canvas.configure(yscrollcommand=self.st_vsb.set)
        self.st_canvas.grid(row=1, column=0, sticky="nsew")
        self.st_vsb.grid(row=1, column=1, sticky="ns")
        self.st_inner = ttk.Frame(self.st_canvas)
        win = self.st_canvas.create_window((0, 0), window=self.st_inner,
                                           anchor="nw")
        self.st_inner.bind("<Configure>",
                           lambda e: self.after_idle(self._update_st_scroll))
        self.st_canvas.bind(
            "<Configure>",
            lambda e: (self.st_canvas.itemconfigure(win, width=e.width),
                       self.after_idle(self._fit_st_cols),
                       self.after_idle(self._update_st_scroll)))
        self.st_canvas.bind(
            "<MouseWheel>",
            lambda e: self.st_canvas.yview_scroll(int(-e.delta / 120), "units"))
        self._st_cols = (("编号", 62), ("名称", 155), ("IP", 125),
                         ("端口", 58), ("是否需要校验", 105),
                         ("持续时间/次数", 140), ("目标扭矩", 105),
                         ("操作", 215))
        self._st_base = [w for _t, w in self._st_cols]

    def _fit_st_cols(self):
        """工作台表格: 表头与数据列宽一致"""
        self._fit_cols(self.st_head, self.st_inner, self.st_canvas, self._st_base)

    def _update_st_scroll(self):
        """只有数据超出可视高度时才显示滚动条, 否则隐藏并回到顶部"""
        if not hasattr(self, "st_canvas") or not self.st_canvas.winfo_exists():
            return
        self.st_inner.update_idletasks()
        need = self.st_inner.winfo_reqheight() > max(1, self.st_canvas.winfo_height())
        if need:
            self.st_vsb.grid()
        else:
            self.st_vsb.grid_remove()
            self.st_canvas.yview_moveto(0)
        self.st_canvas.configure(scrollregion=self.st_canvas.bbox("all"))

    def _station_add(self, prefill_model=None, position_id=None):
        model_name = str(prefill_model or "").strip()
        models = [m for m in self.data["models"] if m.get("name") == model_name]
        model = models[0] if models else (self.data["models"][0]
                                          if self.data["models"] else {})
        sug = station_store.suggest_target(model)
        # 默认命名: 工作台1、工作台2、工作台3…(取第一个未占用的编号)
        used = {s.get("name") for s in self.data["stations"]}
        n = 1
        while f"工作台{n}" in used:
            n += 1
        st = station_store.normalize_station({
            "id": self._new_station_id(),
            "name": f"工作台{n}",
            "model": model.get("name") or "",
            "position_id": str(position_id or ""),
            "target_torque": sug if sug > 0 else 1.0,
            "calib_targets": (f"{sug:.3g}" if sug > 0 else "1.0,1.5"),
            "aging_targets": (f"{sug:.3g}:100" if sug > 0 else "2.0:100"),
        })
        self._station_dialog(st, True)
        return st

    def new_station_for(self, model_name, position_id):
        """供工位页「＋ 新建方案」调用: 预填当前电批型号与所属工位"""
        self._station_add(model_name, position_id)

    def _station_dialog(self, st, is_new=False):
        StationDialog(self, dict(st), self.data["models"], self._station_apply, is_new)

    def _station_apply(self, st, old_id, is_new):
        stations = self.data["stations"]
        # 编号由电批型号自动带出; 同一型号绑定多个工作台时自动加序号保证唯一
        sid = str(st.get("id") or "").strip() or str(old_id or "")
        used = {x["id"] for x in stations if x["id"] != old_id}
        if sid in used:
            i = 2
            while f"{sid}-{i}" in used:
                i += 1
            sid = f"{sid}-{i}"
        st = dict(st, id=sid)
        target = None
        for x in stations:
            if x["id"] == old_id:
                target = x
                break
        if target is None:
            target = {}
            stations.append(target)
        target.update(st)
        self._save()
        self._refresh_stations()
        # 方案参数已更新: 正在使用它的工位立刻生效, 不用重新点选方案
        try:
            self.app.refresh_station_consumers(sid)
        except Exception:
            pass
        # 该方案属于某个工位但工位当前用的不是它时, 询问是否切换:
        # 避免"改了方案参数, 工位却仍在跑旧方案"
        pid = str(st.get("position_id") or "").strip()
        if pid and hasattr(self.app, "position_by_id"):
            pos = self.app.position_by_id(pid)
            if pos and str(pos.get("active_station") or "") != sid:
                if messagebox.askyesno(
                        "切换当前方案",
                        f"已保存方案「{st.get('name')}」。\n\n"
                        f"工位「{pos.get('name') or pid}」当前使用的是另一个方案，"
                        "是否立即切换到刚保存的方案？", parent=self):
                    try:
                        self.app.activate_station(pid, sid)
                    except Exception:
                        pass
        return True

    def _new_station_id(self):
        i = len(self.data["stations"]) + 1
        while station_store.find_station({"stations": self.data["stations"]},
                                         "ST%d" % i):
            i += 1
        return "ST%d" % i

    def _station_delete_id(self, sid):
        name = sid
        for s in self.data["stations"]:
            if s["id"] == sid:
                name = s["name"]
        if not messagebox.askyesno("确认", f"删除工作台 {name} ?", parent=self):
            return
        self.data["stations"] = [s for s in self.data["stations"]
                                 if s["id"] != sid]
        self._save()
        self._refresh_stations()

    # ---- 型号 ----
    def _refresh_models(self):
        tree = self.tree_model
        tree.delete(*tree.get_children())
        series_list = list(self.data.get("series") or station_store.default_series())
        for m in self.data["models"]:
            if m["series"] not in series_list:
                series_list.append(m["series"])
        self.cb_series["values"] = series_list
        for series in series_list:
            models = [m for m in self.data["models"] if m["series"] == series]
            models = station_store.sort_models(models)      # 按型号编号从小到大
            pid = "S:" + series
            # 空系列也保留节点(用户可先删光型号, 再逐个录入)
            tree.insert("", "end", iid=pid, text=f"{series} 系列", open=False)
            for m in models:
                pp = int(m.get("pole_pairs") or 0)
                gr = float(m.get("gear_ratio") or 0)
                sp = int(m.get("speed") or 0)
                poles_text = f"{pp}对" if pp else "/"
                if gr <= 0:
                    ratio_text = "/"
                elif abs(gr - 1.0) < 1e-9:
                    ratio_text = "无"
                else:
                    ratio_text = f"{gr:g}"
                tree.insert(pid, "end", iid="M:" + m["name"], text=m["name"],
                            values=(m.get("code", ""),
                                    f"{m['min_torque']:g}~{m['max_torque']:g}",
                                    poles_text, ratio_text,
                                    str(sp) if sp else "/"))
        self.model_picker.set_models(self.data["models"])
        self._refresh_model_admin()

    def _model_click(self, event):
        """点击系列行(名称部分)也能展开/收起该系列"""
        iid = self.tree_model.identify_row(event.y)
        if not iid or not iid.startswith("S:") or event.x < 18:
            return
        if getattr(self, "_drag_moved", False):
            return                      # 拖动排序后不再触发展开/收起
        opened = str(self.tree_model.item(iid, "open")) in ("1", "True", "true")
        self.tree_model.item(iid, open=not opened)

    # ---- 系列拖动排序 ----
    def _model_drag_start(self, event):
        iid = self.tree_model.identify_row(event.y)
        self._drag_iid = iid if iid and iid.startswith("S:") else None
        self._drag_moved = False

    def _model_drag_motion(self, event):
        iid = getattr(self, "_drag_iid", None)
        if not iid:
            return
        target = self.tree_model.identify_row(event.y)
        if not target or not target.startswith("S:") or target == iid:
            return
        kids = [x for x in self.tree_model.get_children("") if str(x).startswith("S:")]
        if iid not in kids or target not in kids:
            return
        self.tree_model.move(iid, "", kids.index(target))
        self._drag_moved = True

    def _model_drag_end(self, event):
        iid = getattr(self, "_drag_iid", None)
        moved = getattr(self, "_drag_moved", False)
        self._drag_iid = None
        self._drag_moved = False
        if not iid or not moved:
            return
        order = [x[2:] for x in self.tree_model.get_children("")
                 if str(x).startswith("S:")]
        if not order:
            return
        self.data["series"] = order
        self._save()
        self.app._append_log("系列顺序已调整: " + " → ".join(order))

    def _model_selected(self):
        sel = self.tree_model.selection()
        if not sel:
            return
        iid = sel[0]
        if iid.startswith("S:"):
            self.mv["series"].set(iid[2:])
            return
        m = station_store.find_model(self.data, iid[2:])
        if not m:
            return
        self.mv["series"].set(m["series"])
        self.mv["name"].set(m["name"])
        self.mv["min_torque"].set(f"{m['min_torque']:g}")
        self.mv["max_torque"].set(f"{m['max_torque']:g}")
        self.mv["speed"].set(str(m["speed"]))
        self.mv["code"].set(str(m.get("code", "")))
        pp = int(m.get("pole_pairs") or 0)
        gr = float(m.get("gear_ratio") or 0)
        self.mv["pole_pairs"].set(str(pp) if pp else "")
        self.mv["gear_ratio"].set(f"{gr:g}" if gr > 0 else "")

    def _model_new(self):
        sel = self.tree_model.selection()
        keep = ""
        if sel and sel[0].startswith("S:"):
            keep = sel[0][2:]
        self.tree_model.selection_remove(*self.tree_model.selection())
        if keep:
            self.mv["series"].set(keep)
        self.mv["name"].set("")
        self.mv["min_torque"].set("0.4")
        self.mv["max_torque"].set("1.0")
        self.mv["speed"].set("0")
        self.mv["pole_pairs"].set("2")
        self.mv["gear_ratio"].set("1")
        self.mv["code"].set("")

    def _model_save(self):
        name = self.mv["name"].get().strip()
        series = self.mv["series"].get().strip().upper()
        if not name:
            messagebox.showwarning("提示", "请填写电批型号名称 (如 APC-00450)")
            return
        if not series:
            messagebox.showwarning("提示", "请填写或选择电批系列")
            return
        lo, hi = _f(self.mv["min_torque"], 0.1), _f(self.mv["max_torque"], 1.0)
        if lo <= 0 or hi <= 0 or lo >= hi:
            messagebox.showwarning("提示", "扭矩范围无效: 需满足 0 < 最小 < 最大")
            return
        pole_pairs = _i(self.mv["pole_pairs"], 0)
        gear_ratio = _f(self.mv["gear_ratio"], 1.0)
        if pole_pairs < 0 or gear_ratio < 0:
            messagebox.showwarning("提示", "电机极对数/减速比不能为负数")
            return
        code = self.mv["code"].get().strip().upper()
        if code and code[0] in ("L", "M"):
            n = station_store.code_num(code)
            if n != float("inf"):
                code = str(int(n))          # L0 -> 210, M1 -> 221
        m = station_store.find_model(self.data, name)
        action = f"修改型号 {name}" if m is not None else f"录入新型号 {name}"
        # 录入/修改型号都属于修改型号库, 需要管理员密码; 只在表单临时填写不保存则不要密码
        if not ask_admin(self, action):
            return
        if m is None:
            m = {"name": name}
            self.data["models"].append(m)
        m.update({
            "series": series, "name": name,
            "min_torque": lo, "max_torque": hi,
            "speed": _i(self.mv["speed"], 0),
            "pole_pairs": pole_pairs,
            "gear_ratio": gear_ratio,
            "code": code,
        })
        if series not in self.data.setdefault("series", []):
            self.data["series"].append(series)
        if not self._save():
            return
        self.tree_model.item("S:" + series, open=True)
        self.tree_model.selection_set("M:" + name)
        self.tree_model.see("M:" + name)
        self.app._append_log(f"型号已保存: {name} ({series}, 编号 {code or '-'})")
        self._notify_models_changed()
        messagebox.showinfo("已保存", f"型号 {name} 已写入 models.json",
                            parent=self.winfo_toplevel())

    def _notify_models_changed(self):
        """型号库/方案更新后: 各工位重新匹配电批编号并刷新方案下拉(无需重连)"""
        try:
            for wb in getattr(self.app, "workbenches", {}).values():
                ct = getattr(wb, "controller_tab", None)
                if ct is not None:
                    try:
                        ct.refresh_model_match()
                    except Exception:
                        pass
                try:
                    self.app._sync_band(wb.position.get("id"))
                except Exception:
                    pass
        except Exception:
            pass

    def _series_add(self):
        name = simpledialog.askstring("新增系列", "请输入系列名称 (如 BP):", parent=self)
        if not name:
            return
        name = name.strip().upper()
        if not name or not re.match(r"^[A-Z]{1,4}$", name):
            messagebox.showwarning("提示", "系列名称只能是 1~4 个英文字母")
            return
        if not ask_admin(self, f"新增系列 {name}"):
            return
        series = self.data.setdefault("series", [])
        if name not in series:
            series.append(name)
        self.mv["series"].set(name)
        if not self._save():
            return
        self.app._append_log(f"已新增系列 {name}，可点「＋ 添加型号」录入该系列型号")

    def _models_reset(self):
        if not self.data.get("models"):
            messagebox.showinfo("提示", "型号库已经是空的", parent=self.winfo_toplevel())
            return
        if not messagebox.askyesno(
                "清空型号库",
                "确定清空全部型号吗？\n\n"
                "所有已录入的型号会被删除(系列保留、站台数据不受影响)，"
                "此操作不可撤销。"):
            return
        if not ask_admin(self, "清空型号库"):
            return
        self.data["models"] = []
        # 解除站台对已删除型号的绑定
        for st in self.data["stations"]:
            st["model"] = ""
        if not self._save():
            return
        self.app._append_log("已清空型号库(系列保留)")
        self._refresh_stations()
        messagebox.showinfo("已清空", "型号库已清空, 系列保留",
                            parent=self.winfo_toplevel())

    def _model_delete(self):
        sel = self.tree_model.selection()
        if not sel:
            return
        iid = sel[0]
        if iid.startswith("S:"):
            return
        name = iid[2:]
        used = [s["name"] for s in self.data["stations"] if s["model"] == name]
        if used:
            messagebox.showwarning("无法删除", f"型号 {name} 已被站台使用: {', '.join(used)}")
            return
        if not ask_admin(self, f"删除型号 {name}"):
            return
        if not messagebox.askyesno("确认", f"删除型号 {name} ?"):
            return
        self.data["models"] = [m for m in self.data["models"] if m["name"] != name]
        if not self._save():
            return
        self.app._append_log(f"型号已删除: {name}")
        messagebox.showinfo("已删除", f"型号 {name} 已从 models.json 删除",
                            parent=self.winfo_toplevel())

    # ---- 站台 ----
    def _refresh_stations(self):
        head = getattr(self, "st_head", None)
        inner = getattr(self, "st_inner", None)
        if head is None or inner is None:
            return
        for w in list(head.winfo_children()):
            w.destroy()
        for w in list(inner.winfo_children()):
            w.destroy()
        f_head = ("Microsoft YaHei", 12, "bold")
        f_body = ("Microsoft YaHei", 11)
        # 表头固定, 不随数据滚动
        for c, (text, _w) in enumerate(self._st_cols):
            ttk.Label(head, text=text, anchor="center", justify="center",
                      font=f_head).grid(
                row=0, column=c, sticky="ew", padx=2, pady=6)
        ttk.Separator(head, orient="horizontal").grid(
            row=1, column=0, columnspan=len(self._st_cols), sticky="ew")
        if not self.data["stations"]:
            ttk.Label(inner, text="暂无工作台, 点右上角「＋ 添加」",
                      font=f_body, foreground="#888").grid(
                row=0, column=0, columnspan=len(self._st_cols), pady=30)
            self.after_idle(self._fit_st_cols)
            self.after_idle(self._update_st_scroll)
            return
        r = 0
        for s in self.data["stations"]:
            calib = station_store.parse_targets(s.get("calib_targets"))
            aging = station_store.parse_target_pairs(s.get("aging_targets"))
            t_mode = s.get("aging_mode", "count") == "time"
            total = sum(c for _t, c in aging)
            loop = (max(1, int(s.get("aging_loop_count", 1) or 1))
                    if s.get("aging_loop_enabled") else 1)
            if aging:
                dur = (f"{total / 60.0:g} 分钟" if t_mode else f"{total:g} 次")
                if loop > 1:
                    dur += f" ×{loop}轮"
            else:
                dur = "-"
            # 目标扭矩列显示老化目标(老化模式下的设定值)
            if aging:
                if len(aging) > 2:
                    target_txt = (", ".join(f"{t:g}" for t, _c in aging[:2])
                                  + ", …, " + f"{aging[-1][0]:g}")
                else:
                    target_txt = ", ".join(f"{t:g}" for t, _c in aging)
            else:
                target_txt = "-"
            vals = (s.get("id", ""), s.get("name", ""), s.get("ip", ""),
                    str(s.get("port", "")),
                    "是" if s.get("calib_enabled", True) else "否",
                    dur, target_txt)
            for c, val in enumerate(vals):
                ttk.Label(inner, text=str(val), anchor="center",
                          justify="center", font=f_body).grid(
                    row=r, column=c, sticky="ew", padx=2, pady=6)
            op = ttk.Frame(inner)
            op.grid(row=r, column=len(vals), padx=2)
            _btn(op, "编辑", lambda x=s: self._station_dialog(x)).pack(
                side="left", padx=(0, 4))
            _btn(op, "删除", lambda x=s: self._station_delete_id(x["id"])).pack(
                side="left", padx=(0, 4))
            # 自动化测试入口统一在工位信息条右上角(按当前方案), 这里不再放
            # 行分隔线单独占一行, 不会压在文字上
            ttk.Separator(inner, orient="horizontal").grid(
                row=r + 1, column=0, columnspan=len(self._st_cols),
                sticky="ew")
            r += 2
        self.after_idle(self._fit_st_cols)
        self.after_idle(self._update_st_scroll)

    # ---- 目标行(可增删) ----
    def _make_scroll_host(self, parent, height):
        """固定高度的目标编辑区: 目标再多也只在这里滚动, 不会把整个参数框撑大"""
        outer = ttk.Frame(parent)
        outer.pack(fill="x", padx=2, pady=(2, 0))
        bg = ttk.Style().lookup("TFrame", "background") or "#f0f0f0"
        canvas = tk.Canvas(outer, height=height, highlightthickness=0,
                           bd=0, bg=bg)
        vsb = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        inner = ttk.Frame(canvas)
        win = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>",
                   lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",
                    lambda e: canvas.itemconfigure(win, width=e.width))
        # 鼠标滚轮: 停在输入框上也能滚动(输入框不在 canvas 事件链上, 临时 bind_all)
        canvas.bind("<Enter>", lambda e: canvas.bind_all(
            "<MouseWheel>",
            lambda ev: canvas.yview_scroll(int(-ev.delta / 120), "units")))
        canvas.bind("<Leave>", lambda e: canvas.unbind_all("<MouseWheel>"))
        canvas.bind("<MouseWheel>",
                    lambda e: canvas.yview_scroll(int(-e.delta / 120), "units"))
        return inner

    def _calib_add_row(self, value=""):
        row = ttk.Frame(self.calib_host)
        row.columnconfigure(1, weight=1)
        lbl = ttk.Label(row, text="目标:", width=5, anchor="e")
        lbl.grid(row=0, column=0, padx=(2, 2))
        var = tk.StringVar(value=str(value))
        ttk.Entry(row, textvariable=var, width=7).grid(
            row=0, column=1, sticky="ew")
        rec = {"frame": row, "var": var, "label": lbl}
        _btn(row, "×", lambda r=rec: self._calib_del_row(r)).grid(
            row=0, column=2, padx=(4, 2))
        self.calib_rows.append(rec)
        self._relabel_rows(self.calib_rows, "目标", self.calib_host, 3)
        return rec

    def _calib_del_row(self, rec):
        if rec not in self.calib_rows:
            return
        rec["frame"].destroy()
        self.calib_rows.remove(rec)
        if not self.calib_rows:
            self._calib_add_row()
        else:
            self._relabel_rows(self.calib_rows, "目标", self.calib_host, 3)

    def _aging_add_row(self, target="", count=""):
        if len(self.aging_rows) >= AGING_TARGET_MAX:
            messagebox.showinfo("提示", f"最多支持 {AGING_TARGET_MAX} 个老化目标",
                                parent=self.winfo_toplevel())
            return None
        row = ttk.Frame(self.aging_host)
        row.columnconfigure(1, weight=2)
        row.columnconfigure(3, weight=1)
        lbl = ttk.Label(row, text="目标:", width=5, anchor="e")
        lbl.grid(row=0, column=0, padx=(2, 2))
        tv = tk.StringVar(value=str(target))
        ttk.Entry(row, textvariable=tv, width=6).grid(
            row=0, column=1, sticky="ew")
        ttk.Label(row, text="次数:").grid(row=0, column=2, padx=(3, 1))
        cv = tk.StringVar(value=str(count))
        ttk.Entry(row, textvariable=cv, width=5).grid(
            row=0, column=3, sticky="ew")
        rec = {"frame": row, "target": tv, "count": cv, "label": lbl}
        _btn(row, "×", lambda r=rec: self._aging_del_row(r)).grid(
            row=0, column=4, padx=(4, 2))
        self.aging_rows.append(rec)
        self._relabel_rows(self.aging_rows, "目标", self.aging_host, 2)
        return rec

    def _aging_del_row(self, rec):
        if rec not in self.aging_rows:
            return
        rec["frame"].destroy()
        self.aging_rows.remove(rec)
        if not self.aging_rows:
            self._aging_add_row()
        else:
            self._relabel_rows(self.aging_rows, "目标", self.aging_host, 2)

    @staticmethod
    def _relabel_rows(rows, prefix, host, cols=2):
        """重新编号并按固定列数排布; 各列等宽拉伸, 充分利用容器宽度"""
        for c in range(cols):
            host.columnconfigure(c, weight=1)
        for i, rec in enumerate(rows, 1):
            rec["label"].configure(text=f"{prefix}{i}:")
            rec["frame"].grid(row=(i - 1) // cols, column=(i - 1) % cols,
                              sticky="ew", padx=(2, 4), pady=1)

    def _set_calib_values(self, values):
        vals = [f"{v:g}" for v in values]
        while len(vals) < 2:
            vals.append("")
        while len(self.calib_rows) > len(vals):
            rec = self.calib_rows.pop()
            rec["frame"].destroy()
        while len(self.calib_rows) < len(vals):
            self._calib_add_row()
        for rec, val in zip(self.calib_rows, vals):
            rec["var"].set(val)
        self._relabel_rows(self.calib_rows, "目标", self.calib_host, 3)

    def _set_aging_values(self, pairs):
        vals = [(f"{t:g}", str(c)) for t, c in pairs] or [("", "")]
        while len(self.aging_rows) > len(vals):
            rec = self.aging_rows.pop()
            rec["frame"].destroy()
        while len(self.aging_rows) < len(vals):
            self._aging_add_row()
        for rec, (t, c) in zip(self.aging_rows, vals):
            rec["target"].set(t)
            rec["count"].set(c)
        self._relabel_rows(self.aging_rows, "目标", self.aging_host, 2)

    def _load_target_boxes(self, s):
        s = s or {}
        self._set_calib_values(station_store.parse_targets(s.get("calib_targets")))
        self._set_aging_values(station_store.parse_target_pairs(s.get("aging_targets")))

    def _collect_targets(self):
        """从多个目标输入框收集校准目标和老化目标; 返回 (calib, aging, error)"""
        calib = []
        for i, rec in enumerate(self.calib_rows, 1):
            txt = rec["var"].get().strip()
            if not txt:
                continue
            try:
                t = float(txt)
            except Exception:
                return None, None, f"校准目标{i} 不是有效数字"
            if t > 0 and t not in calib:
                calib.append(t)
        aging = []
        for i, rec in enumerate(self.aging_rows, 1):
            t_txt = rec["target"].get().strip()
            c_txt = rec["count"].get().strip()
            if not t_txt and not c_txt:
                continue
            if not t_txt or not c_txt:
                return None, None, f"老化目标{i} 需要同时填写目标和次数"
            try:
                t = float(t_txt)
                c = int(float(c_txt))
            except Exception:
                return None, None, f"老化目标{i} 的目标或次数不是有效数字"
            if not any(abs(t - x[0]) < 1e-9 for x in aging):
                aging.append((t, c))
        if not aging:
            return None, None, "请至少填写一个老化目标(目标和次数)"
        return calib, aging, None

    def _station_selected(self):
        sel = self.tree_st.selection()
        if not sel:
            return
        s = station_store.find_station(self.data, sel[0])
        if not s:
            return
        for k, var in self.sv.items():
            if k in ("auto_limits", "aging_loop_enabled"):
                var.set(bool(s.get(k, True if k == "auto_limits" else False)))
            else:
                var.set(str(s.get(k, "")))
        self._load_target_boxes(s)

    def _station_new(self):
        self.tree_st.selection_remove(*self.tree_st.selection())
        for k, var in self.sv.items():
            if k == "auto_limits":
                var.set(True)
            elif k == "aging_loop_enabled":
                var.set(False)
            else:
                var.set("")
        self.sv["protocol"].set("TCP")
        self.sv["ip"].set("192.168.1.123")
        self.sv["port"].set("502")
        self.sv["slave"].set("1")
        self.sv["com"].set("COM3")
        self.sv["baud"].set("115200")
        self.sv["parity"].set("N")
        self.sv["stopbits"].set("1")
        self.sv["program"].set("0")
        self.sv["meter_unit"].set("N.m")
        self.sv["calib_reps"].set("10")
        self.sv["calib_limit_pct"].set("20")
        self.sv["tolerance_pct"].set("5")
        self.sv["aging_loop_count"].set("1")
        self.sv["aging_loop_enabled"].set(False)
        self._load_target_boxes({"calib_targets": "1.0,1.5",
                                 "aging_targets": "2.0:1000"})
        self.sv["tighten_timeout_s"].set("10")
        self.sv["hold_s"].set("0.5")
        self.sv["auto_rev_s"].set("2")
        if self.data["models"]:
            self.sv["model"].set(self.data["models"][0]["name"])

    def _station_save(self):
        name = self.sv["name"].get().strip()
        if not name:
            messagebox.showwarning("提示", "请填写站台名称")
            return
        mid = self.model_picker.value()
        model = station_store.find_model(self.data, mid)
        if not model:
            messagebox.showwarning(
                "提示",
                "电批型号库里没有这个型号。\n"
                "请在输入框下方的列表里选择已有型号, 或先到「电批型号库」添加。")
            return
        program = _i(self.sv["program"], 0)
        if program < 0 or program > 15:
            messagebox.showwarning("提示", "程序号只能是 0~15")
            return
        calib_targets, aging_pairs, err = self._collect_targets()
        if err:
            messagebox.showwarning("提示", err)
            return
        for target in calib_targets:
            if target <= 0:
                messagebox.showwarning("提示", f"校准目标 {target:g} 无效")
                return
            if not station_store.target_in_range(model, target):
                messagebox.showwarning(
                    "超出型号扭矩范围",
                    f"型号 {model['name']} 只允许 {station_store.torque_range_text(model)}，"
                    f"校准目标 {target:g} N.m 超出范围，无法保存。")
                return
        for target, count in aging_pairs:
            if target <= 0:
                messagebox.showwarning("提示", f"老化目标 {target:g} 无效")
                return
            if not station_store.target_in_range(model, target):
                messagebox.showwarning(
                    "超出型号扭矩范围",
                    f"型号 {model['name']} 只允许 {station_store.torque_range_text(model)}，"
                    f"老化目标 {target:g} N.m 超出范围，无法保存。")
                return
            if count <= 0:
                messagebox.showwarning(
                    "提示", f"老化目标 {target:g} 的次数必须大于 0")
                return
        calib_reps = _i(self.sv["calib_reps"], 10)
        if calib_reps <= 0:
            messagebox.showwarning("提示", "校准次数必须大于 0")
            return
        sel = self.tree_st.selection()
        old_sid = sel[0] if sel else None
        sid = old_sid
        if not sid:
            sid = "ST%d" % (len(self.data["stations"]) + 1)
            while station_store.find_station(self.data, sid):
                sid = "ST%d" % (int(sid[2:]) + 1)
        # 编号跟随所选电批型号的「型号编号」; 同型号绑定多个工作台时自动加序号
        new_sid = str(model.get("code") or "").strip()
        if new_sid and new_sid != sid:
            used = {x["id"] for x in self.data["stations"] if x["id"] != old_sid}
            base, i = new_sid, 2
            while new_sid in used:
                new_sid = f"{base}-{i}"
                i += 1
            sid = new_sid
        s = station_store.find_station(self.data, old_sid) if old_sid else None
        if s is None:
            s = {"id": sid}
            self.data["stations"].append(s)
        s.update({
            "id": sid, "name": name, "protocol": self.sv["protocol"].get() or "TCP",
            "ip": self.sv["ip"].get().strip(), "port": _i(self.sv["port"], 502),
            "slave": _i(self.sv["slave"], 1), "com": self.sv["com"].get().strip(),
            "baud": _i(self.sv["baud"], 115200), "parity": self.sv["parity"].get() or "N",
            "stopbits": _i(self.sv["stopbits"], 1), "model": mid, "program": program,
            "target_torque": aging_pairs[0][0],
            "tolerance_pct": _f(self.sv["tolerance_pct"], 5.0),
            "calib_reps": calib_reps,
            "calib_tol_pct": 0.0,   # 校准容差已取消(只记录残差, 不再拦截)
            "calib_limit_pct": _f(self.sv["calib_limit_pct"], 20.0),
            "calib_targets": ",".join(f"{t:g}" for t in calib_targets),
            "aging_targets": station_store.format_target_pairs(aging_pairs),
            "aging_loop_enabled": bool(self.sv["aging_loop_enabled"].get()),
            "aging_loop_count": max(1, _i(self.sv["aging_loop_count"], 1)),
            "meter_unit": self.sv["meter_unit"].get() or "N.m",
            "tighten_timeout_s": _f(self.sv["tighten_timeout_s"], 10.0),
            "hold_s": _f(self.sv["hold_s"], 0.5),
            "auto_rev_s": _f(self.sv["auto_rev_s"], 2.0),
            "auto_limits": bool(self.sv["auto_limits"].get()),
        })
        self._save()
        self._refresh_stations()
        self.tree_st.selection_set(sid)

    def _station_delete(self):
        sel = self.tree_st.selection()
        if not sel:
            return
        sid = sel[0]
        if len(self.data["stations"]) <= 1:
            messagebox.showwarning("提示", "至少保留一个站台")
            return
        if not messagebox.askyesno("确认", f"删除站台 {sid} ?"):
            return
        self.data["stations"] = [s for s in self.data["stations"] if s["id"] != sid]
        self._save()
        self._refresh_stations()

    def _save(self):
        try:
            self.data = station_store.save(self.path, self.data)
        except Exception as e:
            messagebox.showerror(
                "保存失败",
                f"写入 models.json / stations.json 失败:\n{e}\n\n"
                "请确认软件所在目录可写(不要放在只读或受保护目录)。",
                parent=self.winfo_toplevel())
            self.app._append_log(f"保存型号库失败: {e}")
            return False
        self.app.on_stations_changed(self.data)
        self._refresh_models()
        return True


# ---------------- 自动化 ----------------
class AutoTestTab(ttk.Frame):
    """自动化测试页 (原「自动测试」):
      · 默认「扭矩校准 → 老化测试」一次跑完; 本页可取消勾选, 关闭校准直接老化
      · 参数全部来自「测试方案管理」里的站台设置, 从操作列进入时站台已固定
      · 曲线只保留对比图: 柱=扭矩测试仪峰值, 折线=控制器显示扭矩
    """

    def __init__(self, parent, app, fixed_station=None):
        super().__init__(parent)
        self.app = app
        self.fixed_station = dict(fixed_station) if fixed_station else None
        self.samples = []
        self.summary = None
        self.calibration = None
        self.stage_iids = {}
        self.root_iid = None
        self.current_stage = None
        self.run_file = ""
        self.screw_params = {}
        self.sys_info = {}
        self._last_prio_program = None
        self._retest_pending = False
        self._exit_pending = False
        self._stop_clear_pending = False    # 点了停止: 结束后清空本次数据便于重测
        self._auto_rec_started = False
        self._chart_title = ""
        self._mode_text = FLOW_BOTH
        self._offline = False
        # 本页「执行扭矩校准」是否被用户手动改过: 没改过时一律以方案里的
        # 「是否需要校验」为准, 避免方案里没勾选、进入后却仍做校准
        self._calib_user_set = False
        self._build()
        self._apply_ui_font()
        self.refresh_stations()

    def _apply_ui_font(self):
        """自动化窗口字号放大, 保证文字清楚且不被裁切"""
        font = ("Microsoft YaHei", 11)
        small = ("Microsoft YaHei", 10)

        def walk(w):
            for c in w.winfo_children():
                cls = c.winfo_class()
                try:
                    if cls in ("TLabel", "TCheckbutton", "TButton",
                               "TLabelframe", "TEntry", "TCombobox", "Button"):
                        c.configure(font=font)
                    elif cls == "Treeview":
                        c.configure(font=small)
                except Exception:
                    pass
                walk(c)

        walk(self)

    def _build(self):
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)
        cfg = ttk.LabelFrame(
            self, text="自动化测试参数 (校准/老化目标、次数、时序在测试方案管理的编辑窗口里设置)")
        cfg.grid(row=0, column=0, sticky="ew", padx=6, pady=5)

        def _fixed(parent, px):
            # 高度按放大后的字号留足, 否则标签文字会被上下裁切
            h = ttk.Frame(parent, width=px, height=26)
            h.pack(side="left", padx=2)
            h.pack_propagate(False)
            return h

        # 第 1 行: 站台 / 型号 / 批次名称 / 校准开关 (每行独立排布, 不互相挤占列宽)
        row0 = ttk.Frame(cfg)
        row0.grid(row=0, column=0, sticky="ew", padx=3, pady=(2, 0))
        # 站台固定(从测试方案管理的某一行进入)时不再显示站台下拉
        self.var_station = tk.StringVar(
            value=(self.fixed_station or {}).get("name", ""))
        self.cb_station = None
        if self.fixed_station is not None:
            ttk.Label(row0, text="站台:").pack(side="left", padx=(0, 2))
            self.var_station_fixed = tk.StringVar(value=self.var_station.get())
            ttk.Label(row0, textvariable=self.var_station_fixed,
                      foreground="#0a66c2").pack(side="left", padx=(0, 12))
        else:
            ttk.Label(row0, text="站台:").pack(side="left", padx=(0, 2))
            self.cb_station = ttk.Combobox(row0, textvariable=self.var_station,
                                           width=12, state="readonly")
            self.cb_station.pack(side="left", padx=(0, 8))
            self.cb_station.bind("<<ComboboxSelected>>",
                                 lambda e: self._station_pick())
        ttk.Label(row0, text="型号:").pack(side="left", padx=(0, 2))
        self.var_model = tk.StringVar(value="-")
        holder_model = _fixed(row0, 320)
        self._lbl_model = ttk.Label(holder_model, textvariable=self.var_model,
                                    foreground="#0a66c2", anchor="w")
        self._lbl_model.place(x=0, y=0, anchor="nw")
        ttk.Label(row0, text="电批SN码(16位):").pack(side="left", padx=(6, 2))
        self.var_batch = tk.StringVar(value="")
        ttk.Entry(row0, textvariable=self.var_batch, width=20).pack(
            side="left", padx=(0, 8))
        # 校准开关放在过程信息行(精简界面后其它参数行默认隐藏)
        self.var_calib = tk.BooleanVar(value=True)

        # 第 2 行: 扭矩校准目标 / 校准次数
        row1 = ttk.Frame(cfg)
        row1.grid(row=1, column=0, sticky="ew", padx=3, pady=(2, 0))
        self.var_calib_targets_text = tk.StringVar(value="校准目标: -")
        self.var_calib_reps_text = tk.StringVar(value="校准次数: -")
        ttk.Label(row1, textvariable=self.var_calib_targets_text,
                  foreground="#555").pack(side="left")
        ttk.Label(row1, textvariable=self.var_calib_reps_text,
                  foreground="#555").pack(side="left", padx=(18, 0))

        # 第 3 行: 老化目标
        row2 = ttk.Frame(cfg)
        row2.grid(row=2, column=0, sticky="ew", padx=3, pady=(2, 0))
        self.var_aging_targets_text = tk.StringVar(value="老化目标: -")
        ttk.Label(row2, textvariable=self.var_aging_targets_text,
                  foreground="#555").pack(side="left")

        # 第 4 行: 仪表单位 / 时序参数
        row3 = ttk.Frame(cfg)
        row3.grid(row=3, column=0, sticky="ew", padx=3, pady=(2, 0))
        self.var_unit = tk.StringVar(value="仪表单位: -")
        self.var_timeout = tk.StringVar(value="拧紧超时: -")
        self.var_hold = tk.StringVar(value="OK后等待: -")
        self.var_rev = tk.StringVar(value="反转时间: -")
        for i, v in enumerate((self.var_unit, self.var_timeout,
                               self.var_hold, self.var_rev)):
            ttk.Label(row3, textvariable=v, foreground="#555").pack(
                side="left", padx=(0 if i == 0 else 18, 0))

        # 第 5 行: 控制器当前程序 / 程序转速读取与修改
        row4 = ttk.Frame(cfg)
        row4.grid(row=4, column=0, sticky="ew", padx=3, pady=(2, 0))
        self.var_cur_program = tk.StringVar(value="当前程序: -")
        ttk.Label(row4, textvariable=self.var_cur_program,
                  foreground="#0a66c2").pack(side="left")
        self.var_cur_prio = tk.BooleanVar(value=False)
        self.chk_prio = ttk.Checkbutton(
            row4, text="当前程序优先", variable=self.var_cur_prio,
            command=self._toggle_current_program)
        self.chk_prio.pack(side="left", padx=(16, 0))
        ttk.Label(row4, text="程序转速(rpm):").pack(side="left", padx=(16, 2))
        self.var_prog_speed = tk.StringVar(value="")
        self.ent_speed = ttk.Entry(row4, textvariable=self.var_prog_speed, width=8)
        self.ent_speed.pack(side="left")
        self.btn_read_program = ttk.Button(row4, text="读取程序参数",
                                           command=self._read_program)
        self.btn_read_program.pack(side="left", padx=(10, 2))
        self.btn_write_speed = ttk.Button(row4, text="写入转速",
                                          command=self._write_speed)
        self.btn_write_speed.pack(side="left", padx=2)

        # 第 6 行: 动态信息 (电批参数 / 文件 / 状态 / 按键)
        info = ttk.Frame(cfg)
        info.grid(row=5, column=0, sticky="ew", padx=3, pady=(3, 2))
        line1 = ttk.Frame(info)
        line1.pack(fill="x")
        holder1 = ttk.Frame(line1, width=560, height=26)
        holder1.pack(side="left")
        holder1.pack_propagate(False)
        self.var_screw_info = tk.StringVar(value="电批参数: 未读取")
        ttk.Label(holder1, textvariable=self.var_screw_info,
                  foreground="#0a66c2").place(x=0, y=0, anchor="nw")
        holder2 = ttk.Frame(line1, width=210, height=26)
        holder2.pack(side="left", padx=(10, 0))
        holder2.pack_propagate(False)
        self.var_file = tk.StringVar(value="")
        ttk.Label(holder2, textvariable=self.var_file,
                  foreground="#888").place(x=0, y=0, anchor="nw")
        holder4 = ttk.Frame(line1, width=280, height=26)
        holder4.pack(side="left", padx=(10, 0))
        holder4.pack_propagate(False)
        self.var_info = tk.StringVar(value="")
        ttk.Label(holder4, textvariable=self.var_info,
                  foreground="#555").place(x=0, y=0, anchor="nw")
        self.var_keys = tk.StringVar(
            value="按键键值: 启动 - / 方向 -    门槛: 启动 - / 方向 -")
        ttk.Label(info, textvariable=self.var_keys, foreground="#0a66c2",
                  font=("Consolas", 10, "bold")).pack(fill="x", pady=(2, 0))

        # 精简界面: 只保留曲线与测试过程信息, 其余参数到「方案与型号」里查看/修改
        for _w in (row1, row2, row3, row4, info):
            _w.grid_remove()
        self.var_mode_text = tk.StringVar(value=FLOW_BOTH)
        self.var_progress = tk.StringVar(value="就绪")
        proc = ttk.Frame(self)
        proc.grid(row=1, column=0, sticky="ew", padx=8, pady=(4, 2))
        ttk.Label(proc, textvariable=self.var_mode_text, foreground="#0a66c2",
                  font=("Microsoft YaHei", 12, "bold")).pack(side="left")
        self.lbl_proc_progress = ttk.Label(
            proc, textvariable=self.var_progress, foreground="#b45309",
            font=("Microsoft YaHei", 12, "bold"))
        self.lbl_proc_progress.pack(side="left", padx=18)
        self.chk_calib = ttk.Checkbutton(
            proc, text="执行扭矩校准 (关闭=直接老化)",
            variable=self.var_calib, command=self._on_calib_toggle)
        self.chk_calib.pack(side="right", padx=(0, 6))

        # 上: 测试过程树 + 对比曲线;  下: 测量明细
        body = ttk.Frame(self)
        body.grid(row=2, column=0, sticky="nsew", padx=6, pady=2)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=4, minsize=150)
        body.rowconfigure(1, weight=1, minsize=70)
        upper = ttk.Frame(body)
        upper.grid(row=0, column=0, sticky="nsew")
        # 测试过程树已取消展示(保留隐藏对象, 兼容原有记录逻辑); 对比曲线占满整行
        upper.columnconfigure(0, weight=1)
        upper.columnconfigure(1, weight=0)
        upper.rowconfigure(0, weight=1)
        left = ttk.Frame(upper)
        right = ttk.LabelFrame(upper, text="自动化曲线 (柱=测试仪峰值 / 折线=控制器扭矩 / 紫线=电批温度)")
        right.grid(row=0, column=0, columnspan=2, sticky="nsew")
        self.tree = ttk.Treeview(left, show="tree", height=12)
        self.tree.column("#0", width=290, minwidth=180)
        sb = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        hsb = ttk.Scrollbar(left, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=sb.set, xscrollcommand=hsb.set)
        sb.pack(side="right", fill="y")
        hsb.pack(side="bottom", fill="x")
        self.tree.pack(side="left", fill="both", expand=True, padx=3, pady=3)
        self.tree.tag_configure("ok", foreground="#1a7f37")
        self.tree.tag_configure("ng", foreground="#d93025")
        self.tree.tag_configure("stage", foreground="#0a66c2")
        chart_ctl = ttk.Frame(right)
        chart_ctl.pack(fill="x", padx=4, pady=(2, 0))
        self.var_show_temp = tk.BooleanVar(value=False)
        ttk.Checkbutton(chart_ctl, text="温度曲线", variable=self.var_show_temp,
                        command=self._apply_chart_view).pack(side="left")
        ttk.Label(chart_ctl, text="显示宽度:").pack(side="left", padx=(12, 2))
        self.var_chart_width = tk.StringVar(value="50")
        ttk.Entry(chart_ctl, textvariable=self.var_chart_width, width=5).pack(side="left")
        ttk.Label(chart_ctl, text="起始:").pack(side="left", padx=(10, 2))
        self.var_chart_start = tk.StringVar(value="0")
        ttk.Entry(chart_ctl, textvariable=self.var_chart_start, width=5).pack(side="left")
        ttk.Label(chart_ctl, text="结束:").pack(side="left", padx=(10, 2))
        self.var_chart_end = tk.StringVar(value="0")
        ttk.Entry(chart_ctl, textvariable=self.var_chart_end, width=5).pack(side="left")
        ttk.Button(chart_ctl, text="应用", command=self._apply_chart_view).pack(
            side="left", padx=6)
        ttk.Label(chart_ctl, text="(始末填0=默认跟随; 拖动下方滑块查看历史)",
                  foreground="#888").pack(side="left", padx=6)
        self.chart = CompareChart(right, height=300)
        self.chart.set_show_temp(False)      # 温度曲线默认不勾选
        self.chart.pack(fill="both", expand=True, padx=3, pady=3)

        tablef = ttk.LabelFrame(body, text="测量明细 (控制器扭矩 + 扭矩测试仪峰值)")
        tablef.grid(row=1, column=0, sticky="nsew", pady=(4, 0))
        self._tablef = tablef
        self._table_visible = True
        cols = ("seq", "stage", "source", "target", "ctrl", "meter", "dev",
                "judge", "temp", "ngtype", "time", "note")
        heads = ("序号", "阶段", "来源", "目标", "控制器", "仪表", "偏差%", "判定",
                 "温度℃", "NG类型", "时间", "备注")
        widths = (45, 50, 62, 60, 70, 70, 60, 50, 55, 70, 120, 80)
        self.tbl = ttk.Treeview(tablef, columns=cols, show="headings", height=4)
        for c, h, w in zip(cols, heads, widths):
            self.tbl.heading(c, text=h)
            self.tbl.column(c, width=w, anchor="center")
        self.tbl.tag_configure("OK", background="#e6f4ea")
        self.tbl.tag_configure("NG", background="#fde7e7")
        tsb = ttk.Scrollbar(tablef, orient="vertical", command=self.tbl.yview)
        self.tbl.configure(yscrollcommand=tsb.set)
        self.tbl.pack(side="left", fill="both", expand=True, padx=3, pady=3)
        tsb.pack(side="right", fill="y")

        bar = ttk.Frame(self)
        bar.grid(row=3, column=0, sticky="ew", padx=6, pady=(0, 6))
        # 字号放大后一行放不下, 按钮分两行, 避免文字被裁切
        bar_top = ttk.Frame(bar)
        bar_top.pack(fill="x")
        bar_low = ttk.Frame(bar)
        bar_low.pack(fill="x", pady=(4, 0))
        self.btn_start = ttk.Button(bar_top, text="开始测试", command=self._start)
        self.btn_start.pack(side="right", padx=2)
        self.btn_stop = ttk.Button(bar_top, text="重新测试", command=self._stop,
                                   state="disabled")
        self.btn_stop.pack(side="right", padx=2)
        # 暂停: 在安全点(做完当前这颗拧紧/拧松)停住, 可随时继续
        self.btn_pause = ttk.Button(bar_top, text="暂停测试",
                                    command=self._pause_toggle, state="disabled")
        self.btn_pause.pack(side="right", padx=2)
        # 按钮只保留 开始 / 暂停 / 停止 三个动作:
        # 「重新测试」= 停止后再点开始; 「退出测试」= 点右上角关闭窗口(自动停止并清空)
        self.var_progress = tk.StringVar(value="就绪")
        ttk.Label(bar_top, textvariable=self.var_progress, foreground="#b45309",
                  anchor="w",
                  font=("Microsoft YaHei", 10, "bold")).pack(side="left", padx=6)
        self.btn_tbl = ttk.Button(bar_low, text="显示测量明细 ▼",
                                  command=self._toggle_table)
        self.btn_tbl.pack(side="left", padx=2)
        ttk.Button(bar_low, text="导出Excel", command=self._export).pack(
            side="left", padx=2)
        ttk.Button(bar_low, text="导出曲线图片", command=self._export_chart).pack(
            side="left", padx=2)
        ttk.Button(bar_low, text="打开文件夹", command=self._open_folder).pack(
            side="left", padx=2)
        self.var_write_comp = tk.BooleanVar(value=True)
        ttk.Checkbutton(bar_low, text="校准后写补偿",
                        variable=self.var_write_comp).pack(side="left", padx=6)
        self.btn_fs = ttk.Button(bar_low, text="全屏", width=9,
                                 command=self._toggle_fullscreen)
        self.btn_fs.pack(side="right", padx=2)
        # 底部进度标签与本页共用同一个进度变量(过程中贴在曲线上方显示)
        try:
            self.lbl_proc_progress.configure(textvariable=self.var_progress)
        except Exception:
            pass
        # 底部那行不再重复显示进度(进度已贴在曲线上方), 留空即可
        try:
            self.var_blank = tk.StringVar(value="")
            for w in bar_top.winfo_children():
                try:
                    if str(w.cget("textvariable")) == str(self.var_progress):
                        w.configure(textvariable=self.var_blank)
                except Exception:
                    continue
        except Exception:
            pass
        self._toggle_table()

    def _toggle_fullscreen(self):
        """切换自动化测试窗口全屏显示"""
        win = self.winfo_toplevel()
        fn = getattr(win, "toggle_fullscreen", None)
        if callable(fn):
            fn()

    def sync_fullscreen_text(self, on):
        try:
            self.btn_fs.config(text="退出全屏" if on else "全屏")
        except Exception:
            pass

    def stop_all_tests(self):
        """停止所有进行中的测试(自动化 / 定时 / Cmk 自动动作), 并解除暂停"""
        eng = getattr(self.app, "engine", None)
        if eng is None:
            return
        try:
            eng.resume()
        except Exception:
            pass
        active = False
        try:
            active = bool(eng.is_running_test()
                          or getattr(eng, "_cmk_active", False)
                          or getattr(eng, "_cmk_cfg", None) is not None
                          or getattr(eng, "_timed_active", False))
        except Exception:
            active = True
        for cmd in (("stop_run", "timed_stop", "cmk_stop") if active else ()):
            try:
                eng.send(cmd)
            except Exception:
                pass
        try:
            self.btn_pause.config(text="暂停测试")
        except Exception:
            pass

    def _toggle_table(self):
        self._table_visible = not self._table_visible
        body = self._tablef.master
        if self._table_visible:
            body.rowconfigure(1, weight=1, minsize=80)
            self._tablef.grid()
            self.btn_tbl.config(text="隐藏测量明细 ▲")
        else:
            body.rowconfigure(1, weight=0, minsize=0)
            self._tablef.grid_remove()
            self.btn_tbl.config(text="显示测量明细 ▼")

    # ---- 站台联动 ----
    def refresh_stations(self, read_params=True):
        """重新载入方案数据; read_params=False 时不再向控制器发电批参数读取命令
        (方案保存后的同步刷新只更新界面, 否则会和控制器回报形成死循环)"""
        self.data = self.app.station_data
        names = [s["name"] for s in self.data["stations"]]
        if self.cb_station is not None:
            self.cb_station["values"] = names
        if self.fixed_station is not None:
            s = self._station() or self.fixed_station
            self.fixed_station = dict(s)
            self.var_station.set(s.get("name", ""))
            if getattr(self, "var_station_fixed", None) is not None:
                self.var_station_fixed.set(s.get("name", ""))
        elif names and self.var_station.get() not in names:
            self.var_station.set(names[0])
        s = self._station()
        if s:
            self.var_calib.set(bool(s.get("calib_enabled", True)))
            self._calib_user_set = False
        self._station_changed(read_params)

    def set_station(self, station):
        """窗口内切换到另一个站台(仅未运行时); 返回是否切换成功"""
        if str(self.btn_start["state"]) == "disabled":
            messagebox.showwarning("提示", "测试进行中, 请先停止测试再切换站台",
                                   parent=self)
            return False
        if not station:
            return False
        self.fixed_station = dict(station)
        self.var_station.set(station.get("name", ""))
        if getattr(self, "var_station_fixed", None) is not None:
            self.var_station_fixed.set(station.get("name", ""))
        self.refresh_stations()
        self.var_calib.set(bool(station.get("calib_enabled", True)))
        self._calib_user_set = False
        self._station_changed()
        return True

    def _on_calib_toggle(self):
        """用户在本页手动勾选/取消「扭矩校准」: 本次窗口以手动选择为准,
        直到重新载入方案(再次进入本窗口)才恢复按方案设置。"""
        self._calib_user_set = True
        self._station_changed()

    def _station_pick(self):
        """切换站台时按站台设置同步「是否需要校验」, 之后仍可在本页临时改"""
        s = self._station()
        if s:
            self.var_calib.set(bool(s.get("calib_enabled", True)))
            self._calib_user_set = False
        self._station_changed()

    def _station(self):
        if self.fixed_station is not None:
            # 站台固定: 每次按 id 取最新的站台设置(编辑后立即可用)
            sid = self.fixed_station.get("id")
            for s in self.data.get("stations", []):
                if s.get("id") == sid:
                    return s
            return self.fixed_station
        name = self.var_station.get()
        for s in self.data["stations"]:
            if s["name"] == name:
                return s
        return None

    def _auto_select_station(self):
        """按控制器读到的电批型号编号自动匹配已保存的站台设置"""
        cur = self._station()
        if self.fixed_station is not None:
            return cur          # 从测试方案管理指定了站台, 不再自动切换
        ct = getattr(self.app, "controller_tab", None)
        code = getattr(ct, "_last_model_code", None) if ct is not None else None
        if code is None:
            return cur
        models = station_store.find_models_by_code(self.data, code)
        if not models:
            self.app._append_log(f"电批型号编号 {code} 不在型号库中, 使用当前站台")
            return cur
        names = [m["name"] for m in models]
        sts = station_store.find_stations_by_models(self.data, names)
        if not sts:
            messagebox.showwarning(
                "没有该型号的站台设置",
                f"控制器读到的电批型号: {' / '.join(names)}\n\n"
                f"站台库中还没有为这个型号保存过参数, 将使用当前站台设置。")
            return cur
        if len(sts) == 1:
            s = sts[0]
            if cur is None or cur["id"] != s["id"]:
                self.var_station.set(s["name"])
                self._station_changed()
                self.app._append_log(
                    f"已按电批型号 {' / '.join(names)} 自动选择站台: {s['name']}")
            return s
        labels = [f"{s['name']}  ({s['model']})" for s in sts]
        idx = self._choose_dialog(
            "选择站台",
            f"电批型号 {' / '.join(names)} 对应多个站台设置, 请选择要使用的站台:",
            labels)
        if idx is None:
            return None
        s = sts[idx]
        self.var_station.set(s["name"])
        self._station_changed()
        self.app._append_log(f"已按电批型号选择站台: {s['name']}")
        return s

    def _choose_dialog(self, title, message, options):
        top = tk.Toplevel(self)
        top.title(title)
        try:
            top.transient(self.winfo_toplevel())
            top.grab_set()
        except Exception:
            pass
        ttk.Label(top, text=message, wraplength=400).pack(padx=12, pady=8, anchor="w")
        lb = tk.Listbox(top, height=min(8, max(3, len(options))), width=48)
        for o in options:
            lb.insert("end", o)
        lb.selection_set(0)
        lb.pack(padx=12, pady=4)
        result = {"idx": None}

        def ok(evt=None):
            sel = lb.curselection()
            if sel:
                result["idx"] = int(sel[0])
            top.destroy()

        bar = ttk.Frame(top)
        bar.pack(pady=8)
        ttk.Button(bar, text="确定", command=ok).pack(side="left", padx=6)
        ttk.Button(bar, text="取消", command=top.destroy).pack(side="left", padx=6)
        lb.bind("<Double-Button-1>", ok)
        self.wait_window(top)
        return result["idx"]

    def _station_changed(self, read_params=True):
        s = self._station()
        if not s:
            return
        model = station_store.find_model(self.data, s["model"])
        rng = station_store.torque_range_text(model).replace(" N.m", "")
        self.var_model.set(f"{s['model']} ({rng})")
        calib_targets = station_store.parse_targets(s.get("calib_targets"))
        aging_pairs = station_store.parse_target_pairs(s.get("aging_targets"))
        # 校准点: 自动=按测试仪量程取点; 手动=站台里填写的点位
        manual = str(s.get("calib_mode") or "auto") == "manual"
        fi = None
        try:
            fi = self.app._meter_info()
        except Exception:
            fi = None
        plan = station_store.calib_plan(
            model, (fi or {}).get("model"), calib_targets if manual else None)
        if plan.get("error"):
            self.var_calib_targets_text.set(
                "校准(" + ("手动" if manual else "自动") + "): "
                + plan["error"])
        else:
            self.var_calib_targets_text.set(
                "校准({}): 点位 {}".format(
                    "手动" if manual else "自动",
                    "/".join(f"{p:g}" for p in plan["points"])))
        reps = int(s.get("calib_reps", 10) or 10)
        self.var_calib_reps_text.set(
            f"校准次数: 每点 {reps} 颗"
            if self.var_calib.get() else "校准次数: 已关闭")
        self.var_mode_text.set(FLOW_BOTH if self.var_calib.get() else AGING_LABEL)
        loop_n = (max(1, int(s.get("aging_loop_count", 1) or 1))
                  if s.get("aging_loop_enabled") else 1)
        a_time = s.get("aging_mode", "count") == "time"
        a_unit = "分钟" if a_time else "次"
        self.var_aging_targets_text.set(
            "老化目标(" + ("按时间" if a_time else "按次数") + "): "
            + (", ".join(f"{t:g}→{(c / 60.0):g}{a_unit}" if a_time
                         else f"{t:g}→{c:g}{a_unit}"
                         for t, c in aging_pairs)
               if aging_pairs else "-")
            + (f"   |   循环 {loop_n} 轮" if loop_n > 1 else "   |   循环: 关"))
        self.var_unit.set(f"仪表单位: {s.get('meter_unit', 'N.m')}")
        self.var_timeout.set(f"拧紧超时: {float(s.get('tighten_timeout_s', 10)):g}s")
        self.var_hold.set(f"OK后等待: {float(s.get('hold_s', 0.5)):g}s")
        self.var_rev.set(f"反转时间: {float(s.get('auto_rev_s', 2)):g}s")
        if not self.var_cur_prio.get():
            self.var_cur_program.set(self._program_label())
        if read_params:
            self._read_screw_params(silent=True)

    # ---- 电批参数读取 ----
    def _program_label(self):
        s = self._station()
        sp = s["program"] if s else "-"
        cp = (self.sys_info or {}).get("program")
        if cp is None:
            cp = (self.screw_params or {}).get("program")
        if self.var_cur_prio.get():
            return f"程序: 控制器 {cp if cp is not None else '?'} (优先)"
        if cp is None:
            return f"程序: 站台 {sp}"
        return f"程序: 站台 {sp} / 控制器 {int(cp)}"

    def _target_program(self):
        """当前要读写的程序号: 当前程序优先时用控制器程序, 否则用站台程序号"""
        if self.var_cur_prio.get():
            p = (self.sys_info or {}).get("program")
            if p is None:
                p = (self.screw_params or {}).get("program")
            try:
                return int(p)
            except Exception:
                return None
        s = self._station()
        return int(s["program"]) if s else None

    def _read_screw_params(self, silent=False):
        if not self.app.engine.connected:
            if not silent:
                messagebox.showinfo("提示", "请先在「电批控制器」页连接控制器")
            return
        self.app.engine.send("read_system_info")
        program = self._target_program()
        if program is not None:
            self.app.engine.send("read_program_params", program)

    def _toggle_current_program(self):
        if self.var_cur_prio.get():
            p = (self.sys_info or {}).get("program")
            if p is None:
                if self.app.engine.connected:
                    self.app.engine.send("read_system_info")
                    self.var_info.set("正在读取控制器当前程序…")
                else:
                    self.var_cur_prio.set(False)
                    messagebox.showinfo("提示", "请先在「电批控制器」页连接控制器")
                    return
            else:
                self.var_cur_program.set(self._program_label())
        else:
            self.var_cur_program.set(self._program_label())
        self._read_screw_params(silent=True)

    def _read_program(self):
        if not self.app.engine.connected:
            messagebox.showinfo("提示", "请先在「电批控制器」页连接控制器")
            return
        program = self._target_program()
        if program is None:
            self.app.engine.send("read_system_info")
            self.var_info.set("正在读取控制器当前程序…")
            return
        self.app.engine.send("read_program_params", program)
        self.var_info.set(f"正在读取程序 {program} 参数…")

    def _write_speed(self):
        if not self.app.engine.connected:
            messagebox.showinfo("提示", "请先在「电批控制器」页连接控制器")
            return
        program = self._target_program()
        if program is None:
            messagebox.showinfo("提示", "请先读取控制器当前程序")
            return
        try:
            speed = int(float(self.var_prog_speed.get().strip()))
        except Exception:
            messagebox.showwarning("提示", "请输入有效的程序转速")
            return
        if speed <= 0 or speed > 30000:
            messagebox.showwarning("提示", "转速应在 1~30000 rpm 之间")
            return
        self.app.engine.send("write_program_speed", program, speed)
        self.var_info.set(f"正在写入程序 {program} 转速 {speed} rpm…")

    def _limit_range(self):
        p = self.screw_params or {}
        lo = float(p.get("lower_nm") or 0)
        hi = float(p.get("upper_nm") or 0)
        s = self._station()
        model = station_store.find_model(self.data, s["model"]) if s else None
        if s and p and int(p.get("program") or -1) == int(s["program"]):
            if hi > lo > 0:
                return lo, hi
        if model:
            return model["min_torque"], model["max_torque"]
        return None, None

    def _apply_chart_view(self):
        def _int(var, default):
            try:
                return int(float(var.get().strip()))
            except Exception:
                return default
        width = _int(self.var_chart_width, 50)
        if width <= 0:
            width = 50
            self.var_chart_width.set("50")
        start = max(0, _int(self.var_chart_start, 0))
        end = max(0, _int(self.var_chart_end, 0))
        self.chart.set_show_temp(self.var_show_temp.get())
        self.chart.set_view(width, start, end)

    def _update_screw_info(self):
        p = self.screw_params or {}
        s = self.sys_info or {}
        parts = []
        if p:
            parts.append(f"上限{p.get('upper_nm', 0):.3f}")
            parts.append(f"下限{p.get('lower_nm', 0):.3f}")
            parts.append(f"转速{p.get('speed', '-')}")
        if s:
            parts.append(f"{s.get('voltage', '-')}V")
        self.var_screw_info.set("电批参数: " + " ".join(parts) if parts
                                else "电批参数: 未读取")

    # ---- 开始/停止 ----
    SN_LEN = 16

    def _sn_value(self):
        return str(self.var_batch.get() or "").strip()

    def _check_sn(self):
        """SN码在进入自动化测试前已录入; 开始/重新测试时只校验位数, 不再要求输入"""
        sn = self._sn_value()
        if not sn:
            messagebox.showwarning(
                "提示", "请先输入电批SN码(16位)再开始测试", parent=self)
            return False
        if len(sn) != self.SN_LEN:
            messagebox.showwarning(
                "SN码格式",
                f"电批SN码应为 {self.SN_LEN} 位, 当前 {len(sn)} 位。", parent=self)
            return False
        return True

    def _start(self):
        """开始测试: 任何意外都在这里兜底弹出提示。
        (打包后没有控制台, 若异常发生在界面回调里, 用户只会看到"点了没反应")"""
        try:
            # 测试引擎线程若已退出(异常等原因), 先重启, 否则命令永远没人处理,
            # 界面会一直停在「启动中…」
            eng = getattr(self.app, "engine", None)
            if eng is not None and not eng.is_alive():
                try:
                    eng._stop = False
                except Exception:
                    pass
                eng.start()
                self.app._append_log("测试引擎线程未运行, 已自动重启")
            self._start_impl()
        except Exception as e:
            import traceback
            tb = traceback.format_exc()
            try:
                self.app._append_log("自动化开始失败: " + tb.replace("\n", " | "))
            except Exception:
                pass
            messagebox.showerror(
                "无法开始测试",
                f"{type(e).__name__}: {e}\n\n{tb[-1200:]}", parent=self)

    def _start_impl(self):
        if not self._check_sn():
            return
        # 上一轮数据还在(已结束)时自动清空, 避免两次测试混在一起
        # (「重新测试」= 停止 + 开始, 所以按钮栏不再单独保留它)
        if (str(self.btn_start["state"]) != "disabled"
                and (self.samples or self.summary)):
            self._clear_run_data()
        s = self._auto_select_station()
        if not s:
            if self._station() is None:
                messagebox.showwarning("提示", "请先在测试方案管理页新增方案",
                                       parent=self)
            return
        model = station_store.find_model(self.data, s["model"])
        if not model:
            messagebox.showwarning(
                "提示", "站台绑定的型号不存在, 请到测试方案管理页重新选择",
                parent=self)
            return
        if str(s.get("protocol", "TCP")).upper() == "RTU":
            if not messagebox.askyesno(
                    "提示",
                    "当前站台使用 485 (USB-485) 连接控制器。\n"
                    "实测 USB-485 与扭矩仪 USB 同时使用会互相冲突, 联动测试可能中断。\n"
                    "建议控制器改用网口(TCP)。仍要继续吗?", parent=self):
                return
        # 方案里的「是否需要校验」是唯一基准: 用户没在本页手动改过时,
        # 每次开始前都按方案重新同步一次(方案改了/窗口开着时也不会跑错流程)
        if not self._calib_user_set:
            want_calib = bool(s.get("calib_enabled", True))
            if bool(self.var_calib.get()) != want_calib:
                self.var_calib.set(want_calib)
                self.var_calib_reps_text.set(
                    f"校准次数: 每点 {int(s.get('calib_reps', 10) or 10)} 颗"
                    if want_calib else "校准次数: 已关闭")
        calib_on = bool(self.var_calib.get())
        calib_targets = station_store.parse_targets(s.get("calib_targets"))
        aging_pairs = station_store.parse_target_pairs(s.get("aging_targets"))
        if not aging_pairs:
            messagebox.showwarning(
                "提示", "站台参数里没有老化目标。\n请到「测试方案管理」页编辑该站台填写, 例如: 2.0:1000",
                parent=self)
            return
        aging_mode = "time" if s.get("aging_mode") == "time" else "count"
        aging_targets = [t for t, _ in aging_pairs]
        counts = [c if c > 0 else (60.0 if aging_mode == "time"
                                   else int(s.get("aging_count", 100) or 100))
                  for _, c in aging_pairs]
        for t in aging_targets:
            if not station_store.target_in_range(model, t):
                messagebox.showwarning(
                    "超出型号扭矩范围",
                    f"型号 {model['name']} 只允许 {station_store.torque_range_text(model)}，"
                    f"目标 {t:g} N.m 超出范围，无法测试。", parent=self)
                return
        # 方案里的电批型号必须与控制器当前读到的型号一致, 否则目标/上下限会写错电批
        live_models = []
        try:
            live_models = list(self.app.ctrl_model_names())
        except Exception:
            live_models = []
        if live_models and str(s.get("model") or "") not in live_models:
            messagebox.showwarning(
                "方案与电批不匹配",
                f"当前方案「{s.get('name')}」是给 {s.get('model') or '未填型号'} 用的，\n"
                f"但本工位控制器读到的电批是 {'/'.join(live_models)}。\n\n"
                "请在上方方案下拉里选择与该电批匹配的方案，"
                "或到「方案与型号」页修改方案型号。", parent=self)
            return
        reps = int(s.get("calib_reps", 10) or 10)
        if calib_on and reps <= 0:
            messagebox.showwarning("提示", "校准次数必须大于 0", parent=self)
            return
        program = self._target_program()
        if program is None:
            messagebox.showwarning(
                "提示", "「当前程序优先」需要先连接控制器并读取当前程序。\n"
                        "请到「电批控制器」页连接后再试。", parent=self)
            return
        # ---- 扭矩测试仪状态: 未连接 -> 离线模式 / 等仪表 / 取消 ----
        offline = False
        meter_online = (bool(self.app.worker.connected)
                        and bool(self.app._meter_online()))
        meter_info = self.app._meter_info() if meter_online else None
        meter_model = str((meter_info or {}).get("model") or "")
        if not meter_online:
            choice = ask_choice(
                self, "扭矩测试仪未连接",
                "扭矩测试仪当前未连接或通讯中断。\n\n"
                "① 仅控制器扭矩继续(离线): 老化照常进行, 但只记录控制器扭矩, "
                "判定用控制器自带 OK/NG, 本次不做扭矩校准、不写 Kp/Kb;\n"
                "② 等仪表连接再开始: 数据最准确;\n"
                "③ 取消。",
                [("仅控制器扭矩继续(离线)", "offline"),
                 ("等仪表连接再开始", "wait"),
                 ("取消", None)])
            if choice is None:
                return
            if choice == "offline":
                offline = True
                if calib_on:
                    calib_on = False
                    messagebox.showinfo(
                        "离线模式", "离线模式不做扭矩校准(需要仪表实测值), "
                                    "本次只做老化测试。", parent=self)
            elif choice == "wait":
                # 等仪表真正连上再开始(最多 60 秒), 避免"边跑边等"导致前几颗没数据
                self.var_progress.set("等待扭矩测试仪连接…")
                deadline = time.time() + 60.0
                while time.time() < deadline:
                    try:
                        self.update()
                    except Exception:
                        pass
                    if (bool(self.app.worker.connected)
                            and bool(self.app._meter_online())):
                        break
                    time.sleep(0.3)
                if not (bool(self.app.worker.connected)
                        and bool(self.app._meter_online())):
                    messagebox.showwarning(
                        "仪表未连接",
                        "等待 60 秒扭矩测试仪仍未连接, 本次测试未开始。\n"
                        "请连接仪表后重试, 或选择「仅控制器扭矩继续(离线)」。",
                        parent=self)
                    self.var_progress.set("就绪")
                    return
                meter_info = self.app._meter_info()
                meter_model = str((meter_info or {}).get("model") or "")
        # 校准有效区间: 自动=按测试仪量程取点; 手动=用站台里填写的校准点
        calib_mode = ("manual" if str(s.get("calib_mode") or "auto") == "manual"
                      else "auto")
        plan = None
        if calib_on:
            if calib_mode == "manual" and not calib_targets:
                messagebox.showwarning(
                    "手动校准点",
                    "校准模式为「手动」，但站台参数里没有校准点。\n"
                    "请到「测试方案管理」页填写校准点(如 1.0,1.5,2.0)，"
                    "或把校准模式改成「自动」。", parent=self)
                return
            plan = station_store.calib_plan(
                model, meter_model,
                calib_targets if calib_mode == "manual" else None)
            if plan.get("error"):
                messagebox.showwarning(
                    "无法校准",
                    plan["error"] + "\n\n请重新连接扭矩测试仪, 或取消勾选"
                    "「扭矩校准」只做老化测试。", parent=self)
                return
        hi_eff = float(model.get("max_torque") or 0) or None
        if not offline:
            fs = station_store.meter_full_scale_nm(meter_model)
            if fs:
                hi_eff = min(hi_eff, 0.95 * fs) if hi_eff else 0.95 * fs
        if hi_eff:
            bad = [t for t in aging_targets if float(t) > hi_eff + 1e-9]
            if bad:
                messagebox.showwarning(
                    "超出可用量程",
                    "以下目标超出可用量程(≤ {:.4g} N.m): {}\n\n{}".format(
                        hi_eff, ", ".join(f"{t:g}" for t in bad),
                        "扭矩测试仪有效量程只有 80%FS, 请降低目标或更换大量程测试仪。"
                        if not offline else "请检查型号扭矩上限。"),
                    parent=self)
                return
        # 默认「扭矩校准 → 老化测试」串成一次流程; 取消勾选则只做老化测试
        seq = ["calib", "aging"] if calib_on else ["aging"]
        mode_text = FLOW_BOTH if calib_on else AGING_LABEL
        if offline:
            mode_text = f"{AGING_LABEL} · 离线(仅控制器扭矩)"
        aging_loops = (max(1, int(s.get("aging_loop_count", 1) or 1))
                       if s.get("aging_loop_enabled") else 1)
        if aging_loops > 1:
            mode_text = f"{mode_text} ×{aging_loops}轮"
        if aging_mode == "time":
            mode_text = f"{mode_text} · 按时间老化"
        self._mode_text = mode_text
        self.var_mode_text.set(mode_text)
        self._offline = offline
        self.samples = []
        self.summary = None
        self.calibration = None
        self.stage_iids = {}
        self.current_stage = None
        self.root_iid = None
        self._retest_pending = False
        self._exit_pending = False
        self._clear_run_data()
        batch = self.var_batch.get().strip() or datetime.now().strftime("批次_%Y%m%d_%H%M%S")
        self.var_batch.set(batch)
        self._chart_title = f"{batch} · {mode_text} · {s['name']}"
        self.chart.set_title(self._chart_title)
        cfg = {
            "mode": seq[0],
            "sequence": seq,
            "mode_text": mode_text,
            "batch_name": batch,
            "station": s,
            "model": model,
            "program": program,
            # 转速始终沿用控制器当前程序设定, 不在站台里覆盖
            "speed": 0,
            "use_current_program": bool(self.var_cur_prio.get()),
            "angle": 0,
            "calib_targets": calib_targets,
            "calib_mode": calib_mode,
            "aging_targets": aging_targets,
            "targets": calib_targets if calib_on else aging_targets,
            "target_counts": counts,
            "aging_loops": aging_loops,
            "aging_mode": aging_mode,
            "limit_lower": self._limit_range()[0],
            "limit_upper": self._limit_range()[1],
            "tolerance_pct": float(s.get("tolerance_pct", 5.0) or 5.0),
            "calib_reps": reps,
            "calib_tol_pct": float(s.get("calib_tol_pct", 1.0) or 1.0),
            "calib_limit_pct": float(s.get("calib_limit_pct", 20.0) or 20.0),
            "auto_limits": bool(s.get("auto_limits", True)),
            # 自动化时序: 拧紧超时 / OK后等待 / 反转时间
            "tighten_timeout_s": float(s.get("tighten_timeout_s", 10.0) or 10.0),
            "fasten_timeout_s": float(s.get("tighten_timeout_s", 10.0) or 10.0),
            "hold_s": float(s.get("hold_s", 0.5) or 0.0),
            "reverse_s": float(s.get("auto_rev_s", 2.0) or 0.0),
            "meter_unit": s.get("meter_unit", "N.m"),
            "meter_offline": offline,
            "meter_offline_reason": ("启动时仪表未连接(仅控制器扭矩)"
                                     if offline else ""),
            "write_comp": bool(self.var_write_comp.get()),
            # 曲线: 从控制器曲线缓冲按索引增量拉取(不丢点);
            # 拉取周期 50ms 兼顾通讯稳定, 轮询兜底采样 2ms(原 5ms)提高点密度
            "curve_tail_s": 0.4,
            "curve_poll_ms": 50,
            "curve_save": True,
            "sample_dt": 0.002,
            "conn": {
                "protocol": s["protocol"], "ip": s["ip"], "port": s["port"],
                "slave": s["slave"], "com": s["com"], "baud": s["baud"],
                "parity": s["parity"], "stopbits": s["stopbits"], "timeout": 1.2,
            },
            "mock": bool(s.get("mock", False)),
        }
        self.btn_start.config(state="disabled")
        self.btn_stop.config(state="normal")
        self.btn_pause.config(state="normal", text="暂停测试")
        self.chk_prio.config(state="disabled")
        self.ent_speed.config(state="disabled")
        self.btn_read_program.config(state="disabled")
        self.btn_write_speed.config(state="disabled")
        self.var_progress.set("启动中…")
        self.app.engine.send("start_run", cfg)
        # 开始后直接跳到该工位的监测画面(单画面), 自动化窗口自动收起,
        # 测试继续在后台运行; 要停止/暂停再点该工位的「自动化测试」即可。
        self.after(300, self._jump_to_monitor)
        # 15 秒还没任何进度(控制器/引擎无响应)就给出明确提示, 不再"一直启动中"
        self.after(15000, self._start_watch)
        plan_txt = ""
        if plan:
            plan_txt = (" 校准({}) 点位={} 仪表满量程={:g}N.m".format(
                "手动" if calib_mode == "manual" else "自动",
                "/".join(f"{p:g}" for p in plan["points"]),
                float(plan.get("fs") or 0)))
        self.app._append_log(
            f"自动化测试请求: {mode_text} 站台={s['name']} 批次={batch} "
            f"程序={program} 老化目标={aging_targets} 老化次数={counts} "
            f"型号={model['name']}{plan_txt}"
            + (" [离线: 仅控制器扭矩]" if offline else ""))

    def _jump_to_monitor(self):
        """开始测试后: 主界面跳到该工位的监测单画面, 本窗口收起(测试继续后台运行)"""
        try:
            host = getattr(self.app, "host", None)
            pid = (getattr(self.app, "position", None) or {}).get("id")
            if host is not None and pid:
                host.show_monitor_station(pid)
        except Exception:
            pass
        try:
            self.winfo_toplevel().withdraw()
        except Exception:
            pass

    def _dlg_parent(self):
        """弹框的父窗口: 自动化窗口收起时挂到主窗口, 保证提示框看得见"""
        try:
            top = self.winfo_toplevel()
            if top.winfo_viewable():
                return top
        except Exception:
            pass
        return _app_root(self)

    def _start_watch(self):
        """开始后 15 秒仍停在「启动中」→ 说明控制器/引擎没响应, 明确提示"""
        try:
            if str(self.btn_start["state"]) != "disabled":
                return
            if not self.var_progress.get().startswith("启动中"):
                return
            self.var_progress.set("启动超时: 控制器/引擎无响应, 请检查连接后重新开始")
            messagebox.showwarning(
                "启动超时",
                "已等待 15 秒仍未开始测试。请检查:\n"
                "1) 控制器是否已连接(「电批控制器」页看连接状态)\n"
                "2) 扭矩测试仪是否已连接\n"
                "3) 方案型号与控制器当前型号是否一致\n\n"
                "检查后重新点「开始测试」。",
                parent=self._dlg_parent())
        except Exception:
            pass

    def _stop(self):
        """重新测试: 先输管理员密码确认; 确认后等本次拧紧+拧松结束再停,
        本次测试结束并把当前界面数据清空以便重测(已保存的测试记录不受影响)"""
        running = str(self.btn_start["state"]) == "disabled"
        if not ask_admin(self, "重新测试(结束本次测试)" if running else "清空本次测试数据"):
            return
        if running:
            self._stop_clear_pending = True
            self.app.engine.send("stop_run")
            self.var_progress.set("正在停止(等本次拧松完成)…")
            self.btn_stop.config(state="disabled")
        else:
            self._clear_run_data()
            self.run_file = ""
            self.var_file.set("")
            self._set_idle()
            self.var_progress.set("已清空本次数据, 可直接重新开始")

    def paused(self):
        """是否处于暂停状态(暂停后按钮显示为开始/继续)"""
        try:
            return not str(self.btn_pause["text"]).startswith("暂停")
        except Exception:
            return False

    def _clear_run_data(self):
        """清除本次测试在界面上产生的数据(样品/明细/曲线/统计)"""
        self.samples = []
        self.summary = None
        self.calibration = None
        self.stage_iids = {}
        self.current_stage = None
        self.root_iid = None
        self.tree.delete(*self.tree.get_children())
        self.tbl.delete(*self.tbl.get_children())
        self.chart.clear()
        self.var_info.set("")
        self.var_progress.set("就绪")

    def _after_run_finished(self):
        if self._stop_clear_pending:
            # 停止测试: 本次测试算结束, 清空曲线/明细/统计以便重测
            # (已经保存到「测试结果」的记录保持不动)
            self._stop_clear_pending = False
            self._clear_run_data()
            self.run_file = ""
            self.var_file.set("")
            self.var_progress.set("已停止本次测试, 可直接重新开始")
        if self._exit_pending:
            self._exit_pending = False
            self._do_exit()

    def _pause_toggle(self):
        """暂停/继续自动化测试"""
        eng = getattr(self.app, "engine", None)
        if eng is None:
            return
        if str(self.btn_pause["text"]).startswith("暂停"):
            eng.pause()
            self.btn_pause.config(text="继续测试")
            self.var_progress.set(
                "已请求暂停: 等本次拧紧+拧松结束后停在安全点, 再点按钮继续")
            try:
                self.app._append_log("自动化测试已暂停")
            except Exception:
                pass
        else:
            eng.resume()
            self.btn_pause.config(text="暂停测试")
            self.var_progress.set("已继续测试")
            try:
                self.app._append_log("自动化测试已继续")
            except Exception:
                pass

    def _exit_test(self):
        """退出测试: 停止所有测试后清空曲线/明细/统计, 回到就绪"""
        if str(self.btn_start["state"]) == "disabled":
            self._exit_pending = True
            self.stop_all_tests()
            self.var_progress.set("正在停止全部测试, 结束后退出…")
            return
        self._do_exit()

    def _do_exit(self):
        self.stop_all_tests()
        self._clear_run_data()
        self.var_info.set("已退出测试")
        self.var_file.set("")
        try:
            self.app._append_log("已退出测试: 曲线/明细/统计已清空")
        except Exception:
            pass

    def reset_run(self):
        """清空本次测试数据并复位到就绪(关闭窗口/重新进入时调用)"""
        self._exit_pending = False
        self._retest_pending = False
        self._stop_clear_pending = False
        self.stop_all_tests()
        self._clear_run_data()
        self.run_file = ""
        self.var_file.set("")
        self.var_progress.set("就绪")
        self._set_idle()
        # 每次重新进入窗口都按方案重新同步「执行扭矩校准」:
        # 方案里没勾选「是否需要校验」时, 这里必须显示为关闭
        s = self._station()
        if s:
            self.var_calib.set(bool(s.get("calib_enabled", True)))
            self._calib_user_set = False
            self.var_calib_reps_text.set(
                f"校准次数: 每点 {int(s.get('calib_reps', 10) or 10)} 颗"
                if self.var_calib.get() else "校准次数: 已关闭")
            self.var_mode_text.set(
                FLOW_BOTH if self.var_calib.get() else AGING_LABEL)

    def _toast(self, title, text, ms=6000):
        """非模态提示框: 显示后自动消失, 不抢焦点、不阻塞测试流程"""
        top = tk.Toplevel(self)
        top.title(title)
        top.transient(self)
        top.resizable(False, False)
        ttk.Label(top, text=text, wraplength=460, justify="left",
                  padding=12).pack()
        ttk.Button(top, text="知道了", command=top.destroy).pack(pady=(0, 10))
        try:
            top.attributes("-topmost", True)
        except Exception:
            pass
        top.after(ms, lambda: top.winfo_exists() and top.destroy())

    def _set_idle(self):
        self.btn_start.config(state="normal")
        self.btn_stop.config(state="disabled")
        self.btn_pause.config(state="disabled", text="暂停测试")
        self.chk_prio.config(state="normal")
        self.ent_speed.config(state="normal")
        self.btn_read_program.config(state="normal")
        self.btn_write_speed.config(state="normal")
        if self._auto_rec_started:
            self._auto_rec_started = False
            try:
                self.app.auto_stop_recording()
            except Exception:
                pass

    # ---- 引擎消息 ----
    def on_engine(self, msg):
        kind = msg[0]
        data = msg[1] if len(msg) > 1 else None
        if kind == "run_start":
            self.run_file = (data or {}).get("file", "")
            self.var_file.set(
                f"文件: {os.path.basename(self.run_file)}" if self.run_file else "")
            name = (data or {}).get("name") or ""
            text = (f"{name + ' | ' if name else ''}{data.get('mode')} | "
                    f"{data.get('station')} | 型号 {data.get('model')} | "
                    f"{datetime.now().strftime('%H:%M:%S')}")
            self.root_iid = self.tree.insert("", "end", text=text, open=True, tags=("stage",))
            self.var_progress.set("测试运行中…")
            # 自动化开始后同步开启「扭矩记录」页的自动记录
            try:
                self._auto_rec_started = self.app.auto_start_recording()
            except Exception:
                self._auto_rec_started = False
        elif kind == "stage":
            parent = data.get("parent") or self.root_iid
            iid = self.tree.insert(parent or "", "end", text=data.get("text", ""),
                                   open=True, tags=("stage",))
            self.stage_iids[data.get("key")] = iid
            self.current_stage = data.get("key")
        elif kind == "calib_point":
            parent = self.stage_iids.get(self.current_stage) or self.root_iid
            mean = data.get("mean")
            dev = data.get("dev_pct")
            txt = (f"校准: 设定 {data.get('target', 0):.4f} N.m  "
                   f"实测均值 {'-' if mean is None else f'{mean:.4f}'}  "
                   f"偏差 {'-' if dev is None else f'{dev:+.2f}%'}  "
                   f"({data.get('n', 0)} 次)")
            self.tree.insert(parent or "", "end", text=txt, tags=("ok",))
            self.var_progress.set(txt)
        elif kind == "calib_plan":
            parent = self.stage_iids.get("calib") or self.root_iid
            notes = (data or {}).get("notes") or []
            txt = ("校准量程: 仪表 {} 满量程 {:g} N.m, 有效区间 {:.4g} ~ {:.4g} N.m, "
                   "点位 {}, 每点 {} 颗, 采完即写补偿").format(
                       (data or {}).get("meter") or "-",
                       float(data.get("fs") or 0),
                       float(data.get("lo") or 0), float(data.get("hi") or 0),
                       ", ".join(f"{p:g}" for p in (data.get("points") or [])),
                       data.get("reps", 10))
            self.tree.insert(parent or "", "end", text=txt, tags=("stage",))
            for n in notes:
                self.tree.insert(parent or "", "end", text="校准提示: " + n,
                                 tags=("ng",))
            self.var_progress.set(txt)
        elif kind == "calib_retest":
            parent = self.stage_iids.get("calib") or self.root_iid
            mean = data.get("mean")
            dev = data.get("dev_pct")
            txt = ("复测: 设定 {:.4f} N.m  实测均值 {}  偏差 {}  {}".format(
                data.get("target", 0),
                "-" if mean is None else f"{mean:.4f}",
                "-" if dev is None else f"{dev:+.2f}%",
                "通过" if data.get("ok") else "超差"))
            self.tree.insert(parent or "", "end", text=txt,
                             tags=("ok",) if data.get("ok") else ("ng",))
            self.var_progress.set(txt)
        elif kind == "calib_failed":
            msg = (data or {}).get("message") or "扭矩校准失败"
            parent = self.stage_iids.get("calib") or self.root_iid
            self.tree.insert(parent or "", "end", text=msg, tags=("ng",))
            self.var_info.set(msg)
            self.var_progress.set(msg)
        elif kind == "source_switch":
            parent = self.stage_iids.get(self.current_stage) or self.root_iid
            txt = (data or {}).get("text") or ""
            self.tree.insert(parent or "", "end", text=txt, tags=("ng",))
            self.var_info.set(txt)
            self.app._append_log(txt)
        elif kind == "offline_mode":
            self.var_info.set("离线模式: 仅记录控制器扭矩, 判定用控制器 OK/NG, 未校准")
        elif kind == "calibration_result":
            self.calibration = data
            fit = (data or {}).get("fit") or {}
            parent = self.root_iid
            if fit:
                txt = (f"线性补偿: Kp={data.get('kp', 0):.4f}  "
                       f"Kb={data.get('kb', 0):+.4f}  "
                       f"R²={fit.get('r2', 0):.5f}  "
                       f"最大残差 {data.get('max_resid_pct', 0):.3f}%")
                self.tree.insert(parent or "", "end", text=txt, tags=("ok",))
                rt = data.get("retest") or []
                if rt:
                    n_ok = sum(1 for r in rt if r.get("ok"))
                    self.tree.insert(
                        parent or "", "end",
                        text=f"强制复测: {n_ok}/{len(rt)} 点通过",
                        tags=("ok",) if n_ok == len(rt) else ("ng",))
                raw = data.get("written_raw") or ()
                if data.get("written") and len(raw) == 2:
                    self.tree.insert(
                        parent or "", "end",
                        text=f"已写入控制器: 71 Kp={raw[0]}(= {raw[0] / 10.0:.1f}%)  "
                             f"72 Kb={raw[1]}(= {raw[1] / 1000.0:.3f})",
                        tags=("ok",))
                if data.get("reverted"):
                    self.var_info.set("校准复测超差: 已回退原补偿值")
                elif data.get("written"):
                    self.var_info.set("校准完成: 拟合通过, 补偿已写入控制器 71/72")
                else:
                    self.var_info.set("校准完成: 拟合通过(按设置未写入补偿)")
            else:
                self.tree.insert(parent or "", "end",
                                 text="线性补偿: 有效数据不足, 未写入",
                                 tags=("ng",))
        elif kind == "aging_result":
            parent = self.stage_iids.get(self.current_stage) or self.root_iid
            src_txt = ("仪表" if (data or {}).get("source", "meter") == "meter"
                       else "控制器(离线)")
            txt = (f"老化统计[{src_txt}]: 目标 {data.get('target', 0):.4f}  "
                   f"均值 {data.get('mean', 0):.4f}  "
                   f"最大 {data.get('max', 0):.4f}  最小 {data.get('min', 0):.4f}  "
                   f"({data.get('n', 0)} 次)")
            self.tree.insert(parent or "", "end", text=txt, tags=("ok",))
        elif kind == "sample":
            self._add_sample(data)
        elif kind == "progress":
            self.var_progress.set(data.get("text", ""))
        elif kind == "program_params":
            self.screw_params = data or {}
            sp = self.screw_params.get("speed")
            if sp is not None:
                self.var_prog_speed.set(str(int(sp)))
            self.var_cur_program.set(self._program_label())
            self._update_screw_info()
            self.var_info.set(f"已读取程序 {self.screw_params.get('program', '-')} 参数")
        elif kind == "sys_info":
            self.sys_info = data or {}
            self.var_cur_program.set(self._program_label())
            self._update_screw_info()
            if self.var_cur_prio.get():
                p = self.sys_info.get("program")
                if p is not None and int(p) != self._last_prio_program:
                    self._last_prio_program = int(p)
                    self.app.engine.send("read_program_params", int(p))
        elif kind == "compensation_written":
            kp = float(data.get("kp") or 0) / 10.0
            b = float(data.get("b") or 0) / 100.0
            self.var_info.set(f"线性补偿已写入: Kp={kp:.1f}% Kb={b:.2f}kgf.cm")
        elif kind == "run_end":
            self.summary = data
            self.var_progress.set(
                f"完成{data.get('samples', 0)}颗 OK{data.get('ok', 0)} "
                f"NG{data.get('ng', 0)}")
            self.var_info.set("测试完成, 结果已保存"
                              + self._offline_note(data))
            if self.root_iid:
                self.tree.item(self.root_iid,
                               text=self.tree.item(self.root_iid, "text") + "  [完成]")
            self._set_idle()
            self._after_run_finished()
        elif kind == "run_stopped":
            self.var_progress.set(
                f"停止 {data.get('samples', 0)}颗 OK{data.get('ok', 0)} "
                f"NG{data.get('ng', 0)}")
            self._set_idle()
            self._after_run_finished()
        elif kind == "run_error":
            self.var_progress.set("测试中止: " + data.get("message", ""))
            messagebox.showerror("测试中止", data.get("message", ""),
                                 parent=self._dlg_parent())
            self._set_idle()
        elif kind == "meter_missing":
            self.var_progress.set("仪表通讯中断, 最多等待数秒后继续…")
        elif kind == "meter_issue":
            txt = (f"仪表读数异常: {data.get('reason', '')} "
                   f"(控制器正常, 继续老化; 本批次只提示一次)")
            self.var_progress.set(txt)
            parent = self.stage_iids.get(self.current_stage) or self.root_iid
            if parent:
                self.tree.insert(parent, "end", text=txt, tags=("ng",))
            # 非模态提示框: 不阻塞、不需要点确认, 老化照常继续
            try:
                self._toast("仪表读数提示", txt)
            except Exception:
                pass

    def _offline_note(self, data):
        """批次结束时统计里的离线(控制器)数据说明"""
        data = data or {}
        n = int(data.get("offline_samples") or 0)
        if not n:
            return ""
        return f" (其中 {n} 颗为离线控制器数据, 仅作趋势参考)"

    def on_keys(self, data):
        data = data or {}
        if data.get("error"):
            self.var_keys.set("按键键值读取失败: " + str(data["error"]))
            return
        self.var_keys.set(
            "按键键值: 启动 {} / 方向 {}    门槛: 启动 {} / 方向 {}".format(
                data.get("start_value", "-"), data.get("dir_value", "-"),
                data.get("start_th", "-"), data.get("dir_th", "-")))

    def on_ctrl_curve_live(self, data):
        """本页只显示“每颗螺丝一个点”的对比图, 不画拧紧过程曲线"""
        return

    def on_program_ranges(self, data):
        return

    def _add_sample(self, s):
        self.samples.append(s)
        parent = self.stage_iids.get(self.current_stage) or self.root_iid
        meter = "-" if s.get("meter_nm") is None else f"{s['meter_nm']:.4f}"
        dev_txt = "-" if s.get("dev_pct") is None else f"{s['dev_pct']:+.2f}"
        valid = s.get("valid", True)
        ok = valid and s.get("judge") == "OK"
        offline = (s.get("source") == "ctrl")
        shown = (f"{s['use_nm']:.4f}" if (offline and s.get("use_nm") is not None)
                 else meter)
        txt = (f"#{s['seq']} {s['stage']} 目标 {s['target_nm']:.4f}  "
               + ("控制器 " if offline else "仪表 ")
               + f"{shown}  偏差 {dev_txt}%  {s['judge']}")
        if offline:
            txt += "  [离线·控制器扭矩]"
        if not valid:
            txt += f"  [无效: {s.get('invalid_reason') or '无实测数据'}]"
        self.tree.insert(parent or "", "end", text=txt,
                         tags=("ok",) if ok else ("ng",))
        self.tbl.insert("", "end", values=(
            s["seq"], s["stage"], "控制器" if offline else "仪表",
            f"{s['target_nm']:.4f}",
            "-" if s.get("ctrl_nm") is None else f"{s['ctrl_nm']:.4f}",
            meter, dev_txt, s["judge"],
            "-" if s.get("temp_c") is None else f"{s['temp_c']:.1f}",
            sample_ng_type(s), s["time"], s.get("note", "")),
            tags=("OK" if ok else "NG",))
        self.tbl.see(self.tbl.get_children()[-1])
        self.chart.set_samples(self.samples, title=self._chart_title)
        self.var_progress.set(f"已记录 {len(self.samples)} 个样品")

    # ---- 导出 ----
    def _export(self):
        if not self.samples:
            messagebox.showinfo("提示", "没有可导出的数据")
            return
        default = f"自动化_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
        path = filedialog.asksaveasfilename(defaultextension=".xlsx", initialfile=default,
                                            filetypes=[("Excel 文件", "*.xlsx")])
        if not path:
            return
        try:
            from openpyxl import Workbook
            from openpyxl.styles import Font, PatternFill, Alignment
            from openpyxl.utils import get_column_letter
            wb = Workbook()
            ws = wb.active
            ws.title = "汇总"
            head_font = Font(bold=True, color="FFFFFF")
            head_fill = PatternFill("solid", fgColor="2B6CB0")

            def head(row):
                for c in row:
                    c.font = head_font
                    c.fill = head_fill
                    c.alignment = Alignment(horizontal="center")

            valid_rows = [s for s in self.samples if s.get("valid", True)]
            rows = [
                ["批次文件", self.run_file],
                ["电批SN码", self.var_batch.get()],
                ["测试模式", self._mode_text],
                ["站台", self.var_station.get()],
                ["型号", self.var_model.get()],
                ["样品数(总数)", len(self.samples)],
                ["有效样品", len(valid_rows)],
                ["无效样品", len(self.samples) - len(valid_rows)],
                ["OK", sum(1 for s in valid_rows if s["judge"] == "OK")],
                ["NG", sum(1 for s in valid_rows if s["judge"] != "OK")],
                ["合格率(有效)", round(
                    sum(1 for s in valid_rows if s["judge"] == "OK")
                    / max(1, len(valid_rows)) * 100, 2)],
                ["NG类型", " / ".join(
                    f"{k}×{v}" for k, v in _ng_counts(valid_rows).items()) or "-"],
                ["温度记录", "有" if any(s.get("temp_c") is not None
                                        for s in valid_rows) else "无"],
                ["数据来源", ("离线: 仅控制器扭矩" if getattr(self, "_offline", False)
                          else "扭矩测试仪(仪表)")],
                ["来源分段", " / ".join(
                    "{} #{}~{}".format(
                        "仪表" if seg.get("source") == "meter" else "控制器",
                        seg.get("from_seq"), seg.get("to_seq"))
                    for seg in ((self.summary or {}).get("segments") or [])) or "-"],
                ["离线样本数(仅趋势)", (self.summary or {}).get("offline_samples", 0)],
            ]
            for r in rows:
                ws.append(r)
            if self.calibration:
                ws.append([])
                r0 = ws.max_row + 1
                ws.append(["扭矩校准 (v2: 量程内五点 + 强制复测)"])
                head([ws.cell(row=r0, column=1)])
                plan = self.calibration.get("plan") or {}
                if plan:
                    ws.append(["测试仪", self.calibration.get("meter"),
                               "满量程N.m", plan.get("fs")])
                    ws.append(["有效区间N.m",
                               f"{plan.get('lo', 0):g}~{plan.get('hi', 0):g}",
                               "每点颗数", self.calibration.get("reps")])
                ws.append(["设定值N.m", "实测均值N.m", "样本数", "偏差%", "残差%"])
                head([ws.cell(row=ws.max_row, column=i) for i in range(1, 6)])
                for row in self.calibration.get("rows") or []:
                    ws.append([row.get("target"), row.get("mean"), row.get("n"),
                               row.get("dev_pct"), row.get("resid_pct")])
                fit = self.calibration.get("fit") or {}
                if fit:
                    ws.append([])
                    ws.append(["Kp(斜率)", self.calibration.get("kp")])
                    ws.append(["Kb(截距)", self.calibration.get("kb")])
                    ws.append(["R²", fit.get("r2")])
                    ws.append(["最大残差%", self.calibration.get("max_resid_pct")])
                    ws.append(["原补偿Kp/Kb",
                               f"{self.calibration.get('old_kp', 0)} / "
                               f"{self.calibration.get('old_b', 0)}"])
                    ws.append(["已写入补偿", "是" if self.calibration.get("written")
                               else "否"])
                    ws.append(["复测超差已回退",
                               "是" if self.calibration.get("reverted") else "否"])
                rt = self.calibration.get("retest") or []
                if rt:
                    ws.append([])
                    ws.append(["强制复测 设定N.m", "实测均值N.m", "样本数", "偏差%",
                               "结果"])
                    head([ws.cell(row=ws.max_row, column=i) for i in range(1, 6)])
                    for row in rt:
                        ws.append([row.get("target"), row.get("mean"),
                                   row.get("n"), row.get("dev_pct"),
                                   "通过" if row.get("ok") else "超差"])
            ws.column_dimensions["A"].width = 20
            for i in range(2, 6):
                ws.column_dimensions[get_column_letter(i)].width = 14

            s2 = wb.create_sheet("样品数据")
            headers = ["序号", "阶段", "数据来源", "目标N.m", "控制器N.m", "仪表N.m",
                       "偏差%", "判定", "NG类型", "温度℃", "有效", "控制器结果",
                       "时间", "备注"]
            s2.append(headers)
            head([s2.cell(row=1, column=i) for i in range(1, len(headers) + 1)])
            for s in self.samples:
                s2.append([s["seq"], s["stage"],
                           "控制器(离线)" if s.get("source") == "ctrl" else "仪表",
                           s["target_nm"], s.get("ctrl_nm"),
                           s.get("meter_nm"), s.get("dev_pct"), s["judge"],
                           sample_ng_type(s), s.get("temp_c"),
                           "是" if s.get("valid", True) else "否",
                           s.get("ctrl_result"), s["time"], s.get("note", "")])
            for i, w in enumerate((6, 8, 12, 10, 11, 11, 9, 7, 12, 9, 7, 11, 20, 18),
                                  start=1):
                s2.column_dimensions[get_column_letter(i)].width = w

            # 统计: 仪表段与离线(控制器)段分段统计, 绝不混算均值
            s3 = wb.create_sheet("统计")
            s3.append(["数据来源", "数量", "平均", "最大", "最小", "标准偏差"])
            head([s3.cell(row=1, column=i) for i in range(1, 7)])
            for src, title in (("meter", "仪表"), ("ctrl", "控制器(离线)")):
                if src == "meter":
                    vals = [s["meter_nm"] for s in self.samples
                            if s.get("meter_nm") is not None]
                else:
                    vals = [s["use_nm"] for s in self.samples
                            if s.get("source") == "ctrl"
                            and s.get("use_nm") is not None]
                if not vals:
                    continue
                s3.append([title, len(vals), round(sum(vals) / len(vals), 4),
                           round(max(vals), 4), round(min(vals), 4),
                           round(statistics.stdev(vals), 5) if len(vals) > 1 else 0])
            if getattr(self, "_offline", False):
                s3.append([])
                s3.append(["说明", "本次为离线模式: 仅记录控制器扭矩, 未做扭矩校准, "
                                   "未写入 Kp/Kb; 控制器段数据仅作趋势参考。"])
            wb.save(path)
            self.app._append_log(f"自动化测试结果已导出: {path}")
            messagebox.showinfo("完成", f"已导出:\n{path}")
        except Exception as e:
            messagebox.showerror("导出失败", str(e))

    def _export_chart(self):
        default = f"自动化曲线_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
        path = filedialog.asksaveasfilename(
            defaultextension=".png", initialfile=default,
            filetypes=[("PNG 图片", "*.png"), ("JPEG 图片", "*.jpg"),
                       ("PDF 文件", "*.pdf")])
        if not path:
            return
        try:
            self.chart.save_image(path)
            self.app._append_log(f"自动化曲线图片已导出: {path}")
            messagebox.showinfo("完成", f"曲线图片已导出:\n{path}")
        except Exception as e:
            messagebox.showerror("导出失败", str(e))

    def _open_folder(self):
        import subprocess
        folder = os.path.dirname(self.run_file) if self.run_file else os.path.join(app_dir(), "runs")
        try:
            os.makedirs(folder, exist_ok=True)
            os.startfile(folder)
        except Exception:
            try:
                subprocess.Popen(["explorer", folder])
            except Exception as e:
                messagebox.showerror("打开失败", str(e))


# ---------------- 测试结果 ----------------
class ResultsTab(ttk.Frame):
    """历史测试结果: 从 runs/run_*.jsonl 读取已保存的批次,
    支持按日期范围 / 名称ID / 站台 / 型号 查询, 查看对比图与明细, 导出 Excel。"""

    def __init__(self, parent, app):
        super().__init__(parent)
        self.app = app
        self._cache = {}
        self._runs = []
        self._current = None
        self._build()
        self.refresh()

    def _build(self):
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)

        top = ttk.LabelFrame(self, text="历史结果查询")
        top.grid(row=0, column=0, sticky="ew", padx=6, pady=5)
        ttk.Label(top, text="开始日期:").grid(row=0, column=0, sticky="e", padx=3, pady=2)
        self.var_from = tk.StringVar(value="")
        ttk.Entry(top, textvariable=self.var_from, width=12).grid(
            row=0, column=1, sticky="w", padx=3)
        ttk.Label(top, text="结束日期:").grid(row=0, column=2, sticky="e", padx=3)
        self.var_to = tk.StringVar(value="")
        ttk.Entry(top, textvariable=self.var_to, width=12).grid(
            row=0, column=3, sticky="w", padx=3)
        ttk.Label(top, text="站台:").grid(row=0, column=4, sticky="e", padx=3)
        self.var_station = tk.StringVar(value="全部")
        self.cb_station = ttk.Combobox(top, textvariable=self.var_station, width=12,
                                       state="readonly", values=("全部",))
        self.cb_station.grid(row=0, column=5, sticky="w", padx=3)
        ttk.Label(top, text="型号:").grid(row=0, column=6, sticky="e", padx=3)
        self.var_model = tk.StringVar(value="全部")
        self.cb_model = ttk.Combobox(top, textvariable=self.var_model, width=12,
                                     state="readonly", values=("全部",))
        self.cb_model.grid(row=0, column=7, sticky="w", padx=3)
        # 第二行放名称/ID 和按钮, 避免一行控件太多被窗口裁掉
        ttk.Label(top, text="名称/ID:").grid(row=1, column=0, sticky="e", padx=3, pady=2)
        self.var_key = tk.StringVar(value="")
        ttk.Entry(top, textvariable=self.var_key, width=24).grid(
            row=1, column=1, columnspan=2, sticky="w", padx=3)
        ttk.Button(top, text="查询", command=self._apply_filter).grid(
            row=1, column=3, padx=6, pady=2)
        ttk.Button(top, text="刷新", command=self.refresh).grid(
            row=1, column=4, padx=3)
        ttk.Label(top, text="日期格式: 2026-12-18 (留空=不限)",
                  foreground="#888").grid(row=2, column=0, columnspan=6,
                                          sticky="w", padx=6)

        # 左: 批次列表   右: 详情(汇总 + 对比图 + 明细)
        body = ttk.Frame(self)
        body.grid(row=2, column=0, sticky="nsew", padx=6, pady=2)
        body.columnconfigure(0, weight=3, minsize=330)
        body.columnconfigure(1, weight=7)
        body.rowconfigure(0, weight=1)
        left = ttk.LabelFrame(body, text="测试批次 (点选查看右侧详情)")
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 4))
        # 左侧批次列表只保留最关键的几列, 避免列太多挤在一起看不清
        cols = ("time", "name", "rate")
        heads = ("开始时间", "批次名称/ID", "合格率%")
        widths = (112, 130, 58)
        self.tree = ttk.Treeview(left, columns=cols, show="headings",
                                 selectmode="extended")
        for c, h, w in zip(cols, heads, widths):
            self.tree.heading(c, text=h)
            self.tree.column(c, width=w, anchor="center")
        self.tree.column("name", anchor="w")
        self.tree.tag_configure("ng", foreground="#d93025")
        tsb = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        hsb = ttk.Scrollbar(left, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=tsb.set, xscrollcommand=hsb.set)
        tsb.pack(side="right", fill="y")
        hsb.pack(side="bottom", fill="x")
        self.tree.pack(side="left", fill="both", expand=True, padx=3, pady=3)
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._on_select())

        right = ttk.Frame(body)
        right.grid(row=0, column=1, sticky="nsew")
        right.rowconfigure(2, weight=1)
        right.columnconfigure(0, weight=1)
        self.var_summary = tk.StringVar(value="请选择左侧批次查看详情")
        ttk.Label(right, textvariable=self.var_summary, foreground="#333",
                  font=("Microsoft YaHei", 9, "bold"), wraplength=620).grid(
            row=0, column=0, sticky="w", padx=4, pady=(0, 2))
        # 曲线显示范围: 一屏显示多少颗 + 从第几颗开始 (可横向缩放/平移)
        ctl = ttk.Frame(right)
        ctl.grid(row=1, column=0, sticky="ew", padx=2, pady=(0, 2))
        ttk.Label(ctl, text="一屏显示(颗):").pack(side="left")
        self.var_chart_width = tk.StringVar(value="50")
        ttk.Entry(ctl, textvariable=self.var_chart_width, width=6).pack(
            side="left", padx=(2, 8))
        ttk.Label(ctl, text="起始序号:").pack(side="left")
        self.var_chart_start = tk.StringVar(value="0")
        ttk.Entry(ctl, textvariable=self.var_chart_start, width=6).pack(
            side="left", padx=(2, 8))
        ttk.Label(ctl, text="结束序号:").pack(side="left")
        self.var_chart_end = tk.StringVar(value="0")
        ttk.Entry(ctl, textvariable=self.var_chart_end, width=6).pack(
            side="left", padx=(2, 8))
        ttk.Button(ctl, text="应用", width=5,
                   command=self._apply_chart_view).pack(side="left", padx=(0, 6))
        ttk.Button(ctl, text="显示全部", width=8,
                   command=self._show_all_points).pack(side="left", padx=(0, 6))
        ttk.Button(ctl, text="默认跟随", width=8,
                   command=self._reset_chart_view).pack(side="left")
        ttk.Label(ctl, text="(0=跟随最新)", foreground="#888",
                  font=("Microsoft YaHei", 8)).pack(side="left", padx=6)
        self.chart = CompareChart(right, height=280)
        self.chart.grid(row=2, column=0, sticky="nsew", padx=2, pady=2)
        cols2 = ("seq", "stage", "target", "ctrl", "meter", "dev", "judge",
                 "temp", "ngtype", "time", "note")
        heads2 = ("序号", "阶段", "目标", "控制器", "仪表", "偏差%", "判定",
                  "温度℃", "NG类型", "时间", "备注")
        widths2 = (38, 42, 52, 62, 62, 52, 42, 48, 62, 105, 60)
        tblf = ttk.Frame(right)
        tblf.grid(row=3, column=0, sticky="ew", padx=2, pady=(2, 2))
        self.tbl = ttk.Treeview(tblf, columns=cols2, show="headings", height=7)
        for c, h, w in zip(cols2, heads2, widths2):
            self.tbl.heading(c, text=h)
            self.tbl.column(c, width=w, anchor="center")
        self.tbl.tag_configure("OK", background="#e6f4ea")
        self.tbl.tag_configure("NG", background="#fde7e7")
        bsb = ttk.Scrollbar(tblf, orient="vertical", command=self.tbl.yview)
        bhs = ttk.Scrollbar(tblf, orient="horizontal", command=self.tbl.xview)
        self.tbl.configure(yscrollcommand=bsb.set, xscrollcommand=bhs.set)
        bsb.pack(side="right", fill="y")
        bhs.pack(side="bottom", fill="x")
        self.tbl.pack(side="left", fill="both", expand=True)

        bar = ttk.Frame(self)
        bar.grid(row=3, column=0, sticky="ew", padx=6, pady=(0, 6))
        ttk.Button(bar, text="导出所选批次(.xlsx)",
                   command=self._export_selected).pack(side="left", padx=2)
        ttk.Button(bar, text="删除所选记录",
                   command=self._delete_selected).pack(side="left", padx=2)
        ttk.Button(bar, text="打开数据文件夹",
                   command=self._open_folder).pack(side="left", padx=2)

    # ---- 数据读取 ----
    def _run_files(self):
        import glob
        folder = os.path.join(app_dir(), "runs")
        return sorted(glob.glob(os.path.join(folder, "run_*.jsonl")),
                      key=lambda p: os.path.basename(p), reverse=True)

    def _load(self, path):
        try:
            mtime = os.path.getmtime(path)
        except Exception:
            mtime = 0
        hit = self._cache.get(path)
        if hit and hit[0] == mtime:
            return hit[1]
        meta, samples, end = {}, [], None
        try:
            import json
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    typ = obj.get("type")
                    if typ == "meta":
                        meta = obj.get("meta") or {}
                        meta.setdefault("started", obj.get("time", ""))
                    elif typ == "sample":
                        samples.append(obj.get("value") or {})
                    elif typ in ("run_end", "run_stopped", "run_aborted"):
                        end = obj.get("value") or {}
        except Exception:
            pass
        data = {"path": path, "meta": meta, "samples": samples, "end": end}
        self._cache[path] = (mtime, data)
        return data

    def refresh(self):
        data = self.app.station_data if hasattr(self.app, "station_data") else {}
        stations = ["全部"] + [s["name"] for s in data.get("stations", [])]
        models = ["全部"] + [m["name"] for m in data.get("models", [])]
        self.cb_station["values"] = stations
        self.cb_model["values"] = models
        if self.var_station.get() not in stations:
            self.var_station.set("全部")
        if self.var_model.get() not in models:
            self.var_model.set("全部")
        self._runs = [self._load(p) for p in self._run_files()]
        self._apply_filter()

    def _apply_filter(self):
        date_from = self.var_from.get().strip()
        date_to = self.var_to.get().strip()
        station = self.var_station.get()
        model = self.var_model.get()
        key = self.var_key.get().strip().lower()
        rows = []
        for r in self._runs:
            meta = r["meta"] or {}
            started = str(meta.get("started") or "")
            day = started[:10]
            if date_from and day and day < date_from:
                continue
            if date_to and day and day > date_to:
                continue
            if station and station != "全部" and meta.get("station") != station:
                continue
            if model and model != "全部" and meta.get("model") != model:
                continue
            name = str(meta.get("name") or meta.get("batch_name") or "")
            if key and key not in name.lower() and key not in started.lower():
                continue
            rows.append(r)
        self.tree.delete(*self.tree.get_children())
        for r in rows:
            meta = r["meta"] or {}
            samples = r["samples"]
            valid = [s for s in samples if s.get("valid", True)]
            ok = sum(1 for s in valid if s.get("judge") == "OK")
            ng = len(valid) - ok
            rate = round(ok / max(1, len(valid)) * 100, 1)
            name = meta.get("name") or meta.get("batch_name") or "-"
            # 左侧列表三列: 开始时间 / 批次名称 / 合格率 (OK/NG 在右侧汇总显示)
            self.tree.insert("", "end", iid=r["path"], values=(
                meta.get("started", ""), name, rate),
                tags=("ng",) if ng else ())
        children = self.tree.get_children()
        if children:
            self.tree.selection_set(children[0])
        else:
            self._current = None
            self.var_summary.set("没有符合条件的测试记录")
            self.chart.clear()
            self.tbl.delete(*self.tbl.get_children())

    def _on_select(self):
        sel = self.tree.selection()
        if not sel:
            return
        path = sel[0]
        for r in self._runs:
            if r["path"] == path:
                self._current = r
                self._show(r)
                return

    def _show(self, r):
        meta = r["meta"] or {}
        samples = r["samples"]
        valid = [s for s in samples if s.get("valid", True)]
        ok = sum(1 for s in valid if s.get("judge") == "OK")
        ng = len(valid) - ok
        name = meta.get("name") or meta.get("batch_name") or "-"
        ng_kinds = {}
        for s in valid:
            if s.get("judge") != "OK":
                k = sample_ng_type(s) or "NG"
                ng_kinds[k] = ng_kinds.get(k, 0) + 1
        ng_txt = ("  NG类型: " + " / ".join(f"{k}×{v}" for k, v in ng_kinds.items())
                  if ng_kinds else "")
        self.var_summary.set(
            f"{name} | {meta.get('mode', '')} | {meta.get('station', '')} | "
            f"型号 {meta.get('model', '')} | {meta.get('started', '')} | "
            f"样品 {len(samples)}  OK {ok}  NG {ng}" + ng_txt)
        self.chart.set_samples(samples, title=f"{name} · {meta.get('mode', '')}")
        self.tbl.delete(*self.tbl.get_children())
        # 老化测试可能上万条, 明细表只显示前 2000 条, 避免界面卡顿(导出仍含全部)
        for s in samples[:2000]:
            self.tbl.insert("", "end", values=(
                s.get("seq"), s.get("stage"), f"{s.get('target_nm', 0):.4f}",
                "-" if s.get("ctrl_nm") is None else f"{s['ctrl_nm']:.4f}",
                "-" if s.get("meter_nm") is None else f"{s['meter_nm']:.4f}",
                "-" if s.get("dev_pct") is None else f"{s['dev_pct']:+.2f}",
                s.get("judge"),
                "-" if s.get("temp_c") is None else f"{s['temp_c']:.1f}",
                sample_ng_type(s), s.get("time", ""), s.get("note", "")),
                tags=("OK" if s.get("judge") == "OK" else "NG",))
        if len(samples) > 2000:
            self.var_summary.set(self.var_summary.get() + " (明细仅显示前2000条)")
        self._apply_chart_view()

    # ---- 曲线显示范围(宽度 / 起始序号) ----
    def _apply_chart_view(self):
        """按输入框设定的「一屏显示颗数 / 起始 / 结束序号」调整曲线范围"""
        def _int(var, default):
            try:
                return int(float(var.get().strip()))
            except Exception:
                return default
        width = _int(self.var_chart_width, 50)
        if width <= 0:
            width = 50
            self.var_chart_width.set("50")
        start = max(0, _int(self.var_chart_start, 0))
        end = max(0, _int(self.var_chart_end, 0))
        self.chart.set_view(width, start, end)

    def _show_all_points(self):
        """一屏显示当前批次全部数据(宽度=样品数, 起始/结束归零)"""
        n = 0
        if self._current is not None:
            n = sum(1 for s in self._current["samples"] if s.get("valid", True))
        self.var_chart_width.set(str(max(1, n)))
        self.var_chart_start.set("0")
        self.var_chart_end.set("0")
        self._apply_chart_view()

    def _reset_chart_view(self):
        """恢复默认: 一屏 50 颗, 自动跟随最新数据"""
        self.var_chart_width.set("50")
        self.var_chart_start.set("0")
        self.var_chart_end.set("0")
        self._apply_chart_view()

    def _export_selected(self):
        if not self._current:
            messagebox.showinfo("提示", "请先在左侧选择一个测试批次")
            return
        r = self._current
        meta = r["meta"] or {}
        samples = r["samples"]
        default = f"测试结果_{meta.get('name') or '批次'}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
        default = default.replace("/", "_").replace("\\", "_").replace(":", "_")
        path = filedialog.asksaveasfilename(defaultextension=".xlsx", initialfile=default,
                                            filetypes=[("Excel 文件", "*.xlsx")])
        if not path:
            return
        try:
            from openpyxl import Workbook
            from openpyxl.styles import Font, PatternFill, Alignment
            from openpyxl.utils import get_column_letter
            wb = Workbook()
            ws = wb.active
            ws.title = "汇总"
            head_font = Font(bold=True, color="FFFFFF")
            head_fill = PatternFill("solid", fgColor="2B6CB0")

            def head(row):
                for c in row:
                    c.font = head_font
                    c.fill = head_fill
                    c.alignment = Alignment(horizontal="center")

            valid = [s for s in samples if s.get("valid", True)]
            ok = sum(1 for s in valid if s.get("judge") == "OK")
            ng = len(valid) - ok
            rows = [
                ["批次文件", r["path"]],
                ["批次名称/ID", meta.get("name") or meta.get("batch_name") or ""],
                ["测试模式", meta.get("mode")],
                ["站台", meta.get("station")],
                ["型号", meta.get("model")],
                ["开始时间", meta.get("started")],
                ["结束时间", (r["end"] or {}).get("ended", "")],
                ["样品数(总数)", len(samples)],
                ["有效样品", len(valid)],
                ["OK", ok],
                ["NG", ng],
                ["合格率(有效)", round(ok / max(1, len(valid)) * 100, 2)],
                ["NG类型", " / ".join(
                    f"{k}×{v}" for k, v in _ng_counts(valid).items()) or "-"],
                ["温度记录", "有" if any(s.get("temp_c") is not None
                                        for s in valid) else "无"],
            ]
            for row in rows:
                ws.append(row)
            cal = ((r["end"] or {}).get("calibration") or {})
            if cal.get("fit"):
                ws.append([])
                r0 = ws.max_row + 1
                ws.append(["扭矩校准 (线性补偿)"])
                head([ws.cell(row=r0, column=1)])
                ws.append(["设定值N.m", "实测均值N.m", "样本数", "偏差%"])
                head([ws.cell(row=ws.max_row, column=i) for i in range(1, 5)])
                for row in cal.get("rows") or []:
                    ws.append([row.get("target"), row.get("mean"), row.get("n"),
                               row.get("dev_pct")])
                ws.append([])
                ws.append(["Kp(斜率)", cal.get("kp")])
                ws.append(["Kb(截距)", cal.get("kb")])
                ws.append(["R²", (cal.get("fit") or {}).get("r2")])
            ws.column_dimensions["A"].width = 20
            for i in range(2, 6):
                ws.column_dimensions[get_column_letter(i)].width = 14

            s2 = wb.create_sheet("样品数据")
            headers = ["序号", "阶段", "目标N.m", "控制器N.m", "仪表N.m", "偏差%",
                       "判定", "NG类型", "温度℃", "有效", "控制器结果", "时间", "备注"]
            s2.append(headers)
            head([s2.cell(row=1, column=i) for i in range(1, len(headers) + 1)])
            for s in samples:
                s2.append([s.get("seq"), s.get("stage"), s.get("target_nm"),
                           s.get("ctrl_nm"), s.get("meter_nm"), s.get("dev_pct"),
                           s.get("judge"), sample_ng_type(s), s.get("temp_c"),
                           "是" if s.get("valid", True) else "否",
                           s.get("ctrl_result"), s.get("time"), s.get("note", "")])
            for i, w in enumerate((6, 8, 10, 11, 11, 9, 7, 12, 9, 7, 11, 20, 18),
                                  start=1):
                s2.column_dimensions[get_column_letter(i)].width = w
            wb.save(path)
            self.app._append_log(f"测试结果已导出: {path}")
            messagebox.showinfo("完成", f"已导出:\n{path}")
        except Exception as e:
            messagebox.showerror("导出失败", str(e))

    def _delete_selected(self):
        """删除所选测试记录(可多选): 需要管理员密码, 同时删除对应的曲线 CSV"""
        sel = list(self.tree.selection())
        if not sel:
            messagebox.showinfo("提示", "请先在左侧选择要删除的测试记录")
            return
        if not ask_admin(self, f"删除 {len(sel)} 条测试记录"):
            return
        if not messagebox.askyesno(
                "确认删除",
                f"确定删除选中的 {len(sel)} 条测试记录吗？\n\n"
                "对应的样品数据与曲线 CSV 会一起删除，删除后不可恢复。",
                parent=self.winfo_toplevel()):
            return
        removed, errors = 0, []
        for path in sel:
            name = os.path.basename(path)
            rid = name[len("run_"):-len(".jsonl")] if name.startswith("run_") else ""
            try:
                os.remove(path)
                removed += 1
            except Exception as e:
                errors.append(f"{name}: {e}")
                continue
            self._cache.pop(path, None)
            curve = os.path.join(os.path.dirname(path), f"curve_{rid}.csv")
            if os.path.exists(curve):
                try:
                    os.remove(curve)
                except Exception:
                    pass
        self._current = None
        self.refresh()
        self.app._append_log(f"测试结果已删除 {removed} 条")
        if errors:
            messagebox.showwarning("部分删除失败", "\n".join(errors[:10]))
        else:
            messagebox.showinfo("已删除", f"已删除 {removed} 条测试记录")

    def _open_folder(self):
        import subprocess
        folder = os.path.join(app_dir(), "runs")
        try:
            os.makedirs(folder, exist_ok=True)
            os.startfile(folder)
        except Exception:
            try:
                subprocess.Popen(["explorer", folder])
            except Exception as e:
                messagebox.showerror("打开失败", str(e))


class AutoTestWindow(tk.Toplevel):
    """自动化测试窗口: 唯一入口在工位信息条右上角, 固定使用本工位当前方案。"""

    def __init__(self, app, station):
        super().__init__(app)
        self.app = app
        self.station = dict(station or {})
        self.title("自动化测试")
        self._update_title()
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w, h = min(1360, sw - 40), min(900, sh - 50)
        self.geometry("%dx%d+%d+%d" % (w, h, max(0, (sw - w) // 2),
                                       max(0, (sh - h) // 2)))
        self.tab = AutoTestTab(self, app, fixed_station=self.station)
        self.tab.pack(fill="both", expand=True)
        self._fullscreen = False
        self.protocol("WM_DELETE_WINDOW", self.hide)
        self.withdraw()

    def _update_title(self):
        self.title("自动化测试 - %s" % (self.station.get("name") or ""))

    def running(self):
        try:
            return str(self.tab.btn_start["state"]) == "disabled"
        except Exception:
            return False

    def show(self):
        try:
            # 每次进入都是干净状态: 上一轮数据在关闭时已清空, 这里再兜底复位一次
            if not self.running():
                self.tab.reset_run()
            self.transient(self.app.winfo_toplevel())
            self.deiconify()
            self.lift()
            self.focus_force()
            # 短暂置顶, 避免窗口被主界面压在后面
            self.attributes("-topmost", True)
            self.after(800, self._drop_topmost)
        except Exception:
            pass

    def _drop_topmost(self):
        try:
            if self.winfo_exists():
                self.attributes("-topmost", False)
        except Exception:
            pass

    def use_station(self, station):
        """换成另一台站台(测试进行中则拒绝)"""
        if not self.tab.set_station(station):
            return False
        self.station = dict(station)
        self._update_title()
        return True

    def toggle_fullscreen(self):
        """全屏 / 退出全屏 (由「全屏」按钮触发)"""
        self._fullscreen = not self._fullscreen
        try:
            self.attributes("-fullscreen", self._fullscreen)
        except Exception:
            self._fullscreen = False
        try:
            self.tab.sync_fullscreen_text(self._fullscreen)
        except Exception:
            pass

    def exit_fullscreen(self):
        if not self._fullscreen:
            return
        self._fullscreen = False
        try:
            self.attributes("-fullscreen", False)
        except Exception:
            pass
        try:
            self.tab.sync_fullscreen_text(False)
        except Exception:
            pass

    def hide(self):
        """关闭窗口(=退出测试): 停止所有进行中的测试, 清空曲线/明细/统计后隐藏。
        下次再打开是干净的初始状态, 不会残留上一次的测试数据。"""
        if self.running():
            if not messagebox.askyesno(
                    "测试进行中",
                    "当前正在自动化测试, 关闭窗口会停止全部测试并清空本次数据。\n"
                    "确定停止并关闭吗?", parent=self):
                return
        self.tab.stop_all_tests()
        try:
            self.tab.reset_run()
        except Exception:
            pass
        self.exit_fullscreen()
        self.withdraw()


def add_tabs(app, notebook):
    """工作台内的页签: 只放与"本工作台设备"相关的一页(电批控制器)。
    站台/型号管理与测试结果属于全局功能, 由 add_global_tabs 放到主界面。"""
    ctrl = ControllerTab(notebook, app)
    notebook.add(ctrl, text="    电批控制器    ")
    return ctrl, None, None, None


def add_global_tabs(app, notebook):
    """全局页签(主界面): 站台与型号管理 / 历史测试结果"""
    station = StationTab(notebook, app, notebook=notebook)
    notebook.add(station, text="    站台参数    ")
    results = ResultsTab(notebook, app)
    notebook.add(results, text="    测试结果    ")
    return station, results
