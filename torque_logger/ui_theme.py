# -*- coding: utf-8 -*-
"""2.0 界面主题: 浅色卡片式布局 (参考 PrismInspect 风格)

设计要点:
  · 背景: 淡蓝灰 #EEF1F6; 内容: 白色卡片 + 1px 浅边框
  · 左侧: 深色 Logo 区 + 图标导航(选中浅绿底); 底部版本号
  · 顶部: 面包屑 + 状态胶囊 + 主色(墨绿)按钮
  · 字体: 微软雅黑; 标题加粗, 统计数字超大号
"""
import os
import sys
import tkinter as tk
from tkinter import ttk

# ---------------- 配色 ----------------
BG = "#EEF1F6"
CARD = "#FFFFFF"
BORDER = "#E3E7EF"
LINE = "#EEF0F5"
TEXT = "#1F2430"
MUTED = "#6B7280"
ACCENT = "#157A5B"
ACCENT_DARK = "#0F5F47"
ACCENT_SOFT = "#E7F2EE"
DANGER = "#C0392B"
WARN = "#B7791F"
OK = "#1E8E5A"
NAV_BG = "#F7F8FB"
LOGO_BG = "#1B2026"
LOGO_CARD = "#F3F8F5"      # LOGO 图片自身的底色(近白), 让图片与导航区无缝衔接
LOGO_FILE = "logo_fugong.png"


def _resource_path(name):
    """打包后从 _MEIPASS 取资源, 源码运行时取当前目录"""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)

FONT = ("Microsoft YaHei UI", 10)
FONT_S = ("Microsoft YaHei UI", 9)
FONT_B = ("Microsoft YaHei UI", 10, "bold")
FONT_TITLE = ("Microsoft YaHei UI", 20, "bold")
FONT_SEC = ("Microsoft YaHei UI", 12, "bold")
FONT_STAT = ("Microsoft YaHei UI", 24, "bold")
FONT_LOGO = ("Microsoft YaHei UI", 12, "bold")


_CHK_IMGS = []          # 图片必须保活, 否则被 GC 后勾选框变空白


def _fill(img, color, box):
    x0, y0, x1, y1 = box
    img.put(color, to=(x0, y0, x1, y1))


def _install_check_images(st, root):
    """用 14x14 图片替换 clam 的勾选框指示器: 未选=白底灰框, 选中=绿底白勾。
    同时保留禁用态(灰勾)与悬停效果, 应用内所有 TCheckbutton 都生效。"""
    from tkinter import PhotoImage

    def make(selected, disabled=False):
        img = PhotoImage(master=root, width=14, height=14)
        if selected:
            bg = "#BFC4CE" if disabled else ACCENT
            _fill(img, bg, (0, 0, 14, 14))
            mark = "#F2F4F7" if disabled else "#FFFFFF"
            # 对勾: 短线下行 + 长线上行, 线宽 2px
            for x, y in ((3, 7), (4, 8), (5, 9), (6, 9),
                         (7, 8), (8, 7), (9, 6), (10, 5), (11, 4)):
                _fill(img, mark, (x, y, x + 2, y + 2))
        else:
            _fill(img, "#FFFFFF", (0, 0, 14, 14))
            if disabled:
                _fill(img, "#F3F4F7", (0, 0, 14, 14))
            edge = "#D5DAE3" if disabled else BORDER
            _fill(img, edge, (0, 0, 14, 1))
            _fill(img, edge, (0, 13, 14, 14))
            _fill(img, edge, (0, 0, 1, 14))
            _fill(img, edge, (13, 0, 14, 14))
        _CHK_IMGS.append(img)
        return img

    off, on = make(False), make(True)
    off_dis, on_dis = make(False, True), make(True, True)
    # 内建元素无法删除, 改用自定义元素名并重设布局
    st.element_create(
        "TQCheck.indicator", "image", off,
        ("selected", "disabled", on_dis),
        ("disabled", off_dis),
        ("selected", on),
        border=0)
    st.layout("TCheckbutton", [
        ("Checkbutton.padding", {"sticky": "nswe", "children": [
            ("TQCheck.indicator", {"side": "left", "sticky": "w"}),
            ("Checkbutton.focus", {"side": "left", "sticky": "w", "children": [
                ("Checkbutton.label", {"sticky": "nswe"})]})]})])


def apply_theme(root):
    """在创建主窗口后调用一次: 统一所有 ttk 控件的外观"""
    st = ttk.Style(root)
    try:
        st.theme_use("clam")          # clam 才允许自定义颜色
    except Exception:
        pass
    root.configure(bg=BG)

    st.configure(".", background=BG, foreground=TEXT, font=FONT,
                 borderwidth=0, focuscolor=ACCENT)
    st.configure("TFrame", background=BG)
    st.configure("Card.TFrame", background=CARD)
    st.configure("Nav.TFrame", background=NAV_BG)
    st.configure("Logo.TFrame", background=LOGO_BG)

    st.configure("TLabel", background=BG, foreground=TEXT, font=FONT)
    st.configure("Card.TLabel", background=CARD, foreground=TEXT, font=FONT)
    st.configure("Muted.TLabel", background=BG, foreground=MUTED, font=FONT_S)
    st.configure("CardMuted.TLabel", background=CARD, foreground=MUTED, font=FONT_S)
    st.configure("Title.TLabel", background=BG, foreground=TEXT, font=FONT_TITLE)
    st.configure("CardTitle.TLabel", background=CARD, foreground=TEXT, font=FONT_SEC)
    st.configure("Stat.TLabel", background=CARD, foreground=TEXT, font=FONT_STAT)
    st.configure("StatAccent.TLabel", background=CARD, foreground=ACCENT, font=FONT_STAT)
    st.configure("StatDanger.TLabel", background=CARD, foreground=DANGER, font=FONT_STAT)
    st.configure("Logo.TLabel", background=LOGO_BG, foreground="#FFFFFF", font=FONT_LOGO)
    st.configure("LogoS.TLabel", background=LOGO_BG, foreground="#9AA4B2",
                 font=("Microsoft YaHei UI", 8))

    # ---- 按钮 ----
    st.configure("TButton", background=CARD, foreground=TEXT, font=FONT,
                 borderwidth=1, relief="flat", padding=(10, 4),
                 bordercolor=BORDER, lightcolor=CARD, darkcolor=CARD)
    st.map("TButton",
           background=[("disabled", "#F3F4F7"), ("active", ACCENT_SOFT), ("pressed", ACCENT_SOFT)],
           foreground=[("disabled", "#9AA1AC")],
           bordercolor=[("active", ACCENT)])
    st.configure("Accent.TButton", background=ACCENT, foreground="#FFFFFF",
                 font=FONT_B, borderwidth=0, padding=(14, 6))
    st.map("Accent.TButton",
           background=[("disabled", "#9DBFB2"), ("active", ACCENT_DARK),
                       ("pressed", ACCENT_DARK)],
           foreground=[("disabled", "#F2F5F4")])
    st.configure("Ghost.TButton", background=CARD, foreground=TEXT, font=FONT,
                 borderwidth=1, padding=(10, 5), bordercolor=BORDER)
    st.map("Ghost.TButton", background=[("active", LINE)], bordercolor=[("active", ACCENT)])
    st.configure("Danger.TButton", background=CARD, foreground=DANGER, borderwidth=1,
                 padding=(10, 5), bordercolor="#E9C6C2")
    st.map("Danger.TButton", background=[("active", "#FBECEA")])

    # ---- 页签 ----
    st.configure("TNotebook", background=CARD, borderwidth=0, tabmargins=(0, 0, 0, 0))
    st.configure("TNotebook.Tab", background="#F3F5F9", foreground=MUTED,
                 font=FONT, padding=(16, 7), borderwidth=0)
    st.map("TNotebook.Tab",
           background=[("selected", CARD)],
           foreground=[("selected", ACCENT)],
           expand=[("selected", (0, 0, 0, 0))])

    # ---- 表格 ----
    st.configure("Treeview", background=CARD, fieldbackground=CARD, foreground=TEXT,
                 rowheight=30, borderwidth=0, font=FONT)
    st.map("Treeview", background=[("selected", ACCENT_SOFT)],
           foreground=[("selected", TEXT)])
    st.configure("Treeview.Heading", background="#F6F7FA", foreground=MUTED,
                 font=("Microsoft YaHei UI", 9, "bold"), relief="flat",
                 borderwidth=0, padding=(6, 7))
    st.map("Treeview.Heading", background=[("active", LINE)])

    # ---- 输入 ----
    st.configure("TEntry", fieldbackground=CARD, foreground=TEXT, borderwidth=1,
                 bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER, padding=4)
    st.configure("TCombobox", fieldbackground=CARD, background=CARD, foreground=TEXT,
                 borderwidth=1, bordercolor=BORDER, arrowcolor=MUTED, padding=4)
    st.map("TCombobox", fieldbackground=[("readonly", CARD)],
           bordercolor=[("focus", ACCENT)])
    st.configure("TSpinbox", fieldbackground=CARD, bordercolor=BORDER, padding=3)

    # ---- 勾选/单选 ----
    # clam 主题选中时画的是「叉」, 这里用图片元素覆盖成「对勾」
    try:
        _install_check_images(st, root)
    except Exception:
        pass
    st.configure("TCheckbutton", background=CARD, foreground=TEXT, font=FONT,
                 focuscolor=CARD)
    st.map("TCheckbutton", background=[("active", CARD)])
    st.configure("TRadiobutton", background=CARD, foreground=TEXT, font=FONT,
                 focuscolor=CARD)

    # ---- 分组框: 白底浅边框, 标题灰小字 ----
    st.configure("TLabelframe", background=CARD, bordercolor=BORDER,
                 borderwidth=1, relief="solid", padding=6)
    st.configure("TLabelframe.Label", background=CARD, foreground=MUTED,
                 font=("Microsoft YaHei UI", 9, "bold"))
    st.configure("TSeparator", background=BORDER)
    st.configure("TScrollbar", background="#DCE1EA", troughcolor=CARD,
                 borderwidth=0, arrowcolor=MUTED)


class Card(tk.Frame):
    """白色卡片容器: 1px 浅边框 + 内边距"""
    def __init__(self, parent, padding=14, **kw):
        super().__init__(parent, bg=CARD, highlightbackground=BORDER,
                         highlightthickness=1, bd=0, **kw)
        self.body = tk.Frame(self, bg=CARD)
        self.body.pack(fill="both", expand=True, padx=padding, pady=padding)


class StatCard(tk.Frame):
    """统计卡: 小标题 + 超大数字 (+ 后缀)"""
    def __init__(self, parent, title, value="0", suffix="", color=TEXT):
        super().__init__(parent, bg=CARD, highlightbackground=BORDER,
                         highlightthickness=1, bd=0)
        inner = tk.Frame(self, bg=CARD)
        inner.pack(fill="both", expand=True, padx=16, pady=12)
        tk.Label(inner, text=title, bg=CARD, fg=MUTED,
                 font=("Microsoft YaHei UI", 9)).pack(anchor="w")
        row = tk.Frame(inner, bg=CARD)
        row.pack(anchor="w", pady=(4, 0))
        self.lbl_val = tk.Label(row, text=value, bg=CARD, fg=color, font=FONT_STAT)
        self.lbl_val.pack(side="left")
        self.lbl_sfx = tk.Label(row, text=suffix, bg=CARD, fg=MUTED, font=FONT_S)
        self.lbl_sfx.pack(side="left", padx=(4, 0), pady=(8, 0))

    def set(self, value, color=None, suffix=None):
        self.lbl_val.config(text=str(value))
        if color:
            self.lbl_val.config(fg=color)
        if suffix is not None:
            self.lbl_sfx.config(text=suffix)


class NavItem(tk.Frame):
    """一行导航: 图标 + 文字; 选中浅绿底 + 主色文字。sub=True 为工位下的站台子项。"""
    def __init__(self, parent, key, icon, text, on_click, dot=None, sub=False):
        super().__init__(parent, bg=NAV_BG, cursor="hand2")
        self.key = key
        self._selected = False
        self._sub = sub
        fnt = ("Microsoft YaHei UI", 10) if sub else ("Microsoft YaHei UI", 11)
        self._lbl_icon = tk.Label(self, text=icon, bg=NAV_BG, fg=MUTED,
                                  font=("Microsoft YaHei UI", 10 if sub else 12),
                                  width=2)
        self._lbl_icon.pack(side="left", padx=((34 if sub else 18), 0),
                            pady=(6 if sub else 10))
        self._lbl_text = tk.Label(self, text=text, bg=NAV_BG, fg=TEXT, font=fnt,
                                  anchor="w")
        self._lbl_text.pack(side="left", fill="x", expand=True,
                            pady=(6 if sub else 10))
        self._dot = None
        if dot is not None:
            self._dot = tk.Label(self, text="●", bg=NAV_BG, fg=dot,
                                 font=("Microsoft YaHei UI", 8))
            self._dot.pack(side="right", padx=(0, 12))
        for w in (self, self._lbl_icon, self._lbl_text):
            w.bind("<Button-1>", lambda e: on_click(key))
        if self._dot is not None:
            self._dot.bind("<Button-1>", lambda e: on_click(key))
        for w in (self, self._lbl_icon, self._lbl_text):
            w.bind("<Enter>", lambda e: self._hover(True))
            w.bind("<Leave>", lambda e: self._hover(False))

    def _paint(self, bg, fg, icon_fg):
        self.configure(bg=bg)
        for w in (self._lbl_icon, self._lbl_text):
            w.configure(bg=bg)
        self._lbl_text.configure(fg=fg)
        self._lbl_icon.configure(fg=icon_fg)
        if self._dot is not None:
            self._dot.configure(bg=bg)

    def _hover(self, on):
        if self._selected:
            return
        self._paint(ACCENT_SOFT if on else NAV_BG,
                    TEXT if on else TEXT, ACCENT if on else MUTED)

    def set_selected(self, on):
        self._selected = on
        if on:
            self._paint(ACCENT_SOFT, ACCENT, ACCENT)
            self._lbl_text.configure(font=(("Microsoft YaHei UI", 10, "bold")
                                           if self._sub else
                                           ("Microsoft YaHei UI", 11, "bold")))
        else:
            self._paint(NAV_BG, TEXT, MUTED)
            self._lbl_text.configure(font=(("Microsoft YaHei UI", 10)
                                           if self._sub else
                                           ("Microsoft YaHei UI", 11)))

    def set_text(self, text):
        self._lbl_text.configure(text=text)

    def set_dot(self, color):
        if self._dot is not None:
            self._dot.configure(fg=color)


class NavBar(tk.Frame):
    """左侧导航栏: 深色 Logo + 分组导航 + 底部版本"""
    WIDTH = 200

    def __init__(self, parent, on_click):
        super().__init__(parent, bg=NAV_BG, width=self.WIDTH)
        self.pack_propagate(False)
        self.on_click = on_click
        self.items = {}
        self._active = None

        # Logo 区: 优先显示随程序打包的「斧工云智能」LOGO 图片, 缺失时回退文字
        logo = tk.Frame(self, bg=LOGO_CARD, height=98)
        logo.pack(fill="x")
        logo.pack_propagate(False)
        if not self._load_logo(logo):
            box = tk.Frame(logo, bg="#2F6B57", width=34, height=34)
            box.pack(side="left", padx=(16, 10), pady=30)
            box.pack_propagate(False)
            tk.Label(box, text="TQ", bg="#2F6B57", fg="#FFFFFF",
                     font=("Microsoft YaHei UI", 10, "bold")).pack(expand=True)
            col = tk.Frame(logo, bg=LOGO_CARD)
            col.pack(side="left", pady=26)
            tk.Label(col, text="扭矩记录", bg=LOGO_CARD, fg="#1F2430",
                     font=FONT_LOGO).pack(anchor="w")
            tk.Label(col, text="TORQUE LOGGER", bg=LOGO_CARD, fg="#6B7280",
                     font=("Microsoft YaHei UI", 7)).pack(anchor="w")
        tk.Frame(self, bg=BORDER, height=1).pack(fill="x")

        self.mid = tk.Frame(self, bg=NAV_BG)
        self.mid.pack(fill="both", expand=True, pady=(8, 0))

        bottom = tk.Frame(self, bg=NAV_BG)
        bottom.pack(fill="x", side="bottom", pady=(0, 12))
        self.btn_settings = NavItem(bottom, "settings", "⚙", "设置", self.on_click)
        self.btn_settings.pack(fill="x")
        tk.Frame(bottom, bg=BORDER, height=1).pack(fill="x", padx=16, pady=8)
        tk.Label(bottom, text="  本地工作空间", bg=NAV_BG, fg=OK,
                 font=("Microsoft YaHei UI", 9)).pack(anchor="w", padx=16)
        tk.Label(bottom, text="TORQUE LOGGER / 2.0", bg=NAV_BG, fg="#9AA1AC",
                 font=("Microsoft YaHei UI", 7)).pack(anchor="w", padx=16, pady=(2, 0))

    def _load_logo(self, parent):
        """把「斧工云智能」LOGO 图片画在导航左上角(缺失/损坏时返回 False 用文字)"""
        path = _resource_path(LOGO_FILE)
        if not os.path.exists(path):
            return False
        try:
            self._logo_img = tk.PhotoImage(file=path)
        except Exception:
            return False
        tk.Label(parent, image=self._logo_img, bg=LOGO_CARD,
                 bd=0).pack(expand=True)
        return True

    def set_groups(self, groups):
        """groups: [(分组标题, [(key, icon, text, dot_color[, is_sub]), ...]), ...]"""
        for w in self.mid.winfo_children():
            w.destroy()
        self.items = {}
        for title, entries in groups:
            if title:
                tk.Label(self.mid, text=title, bg=NAV_BG, fg="#9AA1AC",
                         font=("Microsoft YaHei UI", 8)).pack(
                    anchor="w", padx=18, pady=(10, 3))
            for entry in entries:
                key, icon, text, dot = entry[:4]
                sub = bool(entry[4]) if len(entry) > 4 else False
                it = NavItem(self.mid, key, icon, text, self.on_click, dot, sub=sub)
                it.pack(fill="x")
                self.items[key] = it
        if self._active in self.items:
            self.items[self._active].set_selected(True)

    def set_active(self, key):
        self._active = key
        for k, it in self.items.items():
            it.set_selected(k == key)
        try:
            self.btn_settings.set_selected(key == "settings")
        except Exception:
            pass

    def update_item(self, key, text=None, dot=None):
        it = self.items.get(key)
        if it is None:
            return
        if text:
            it.set_text(text)
        if dot:
            it.set_dot(dot)


def card_title(parent, text, sub=None):
    """卡片内的标题行(标题 + 可选说明)"""
    head = tk.Frame(parent, bg=CARD)
    tk.Label(head, text=text, bg=CARD, fg=TEXT, font=FONT_SEC).pack(side="left")
    if sub:
        tk.Label(head, text=sub, bg=CARD, fg=MUTED,
                 font=("Microsoft YaHei UI", 8)).pack(side="left", padx=(8, 0), pady=(4, 0))
    return head


def pill(parent, text, fg=ACCENT, bg=ACCENT_SOFT):
    """状态胶囊"""
    lbl = tk.Label(parent, text=text, bg=bg, fg=fg,
                   font=("Microsoft YaHei UI", 8, "bold"), padx=10, pady=3)
    return lbl
