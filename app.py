# -*- coding: utf-8 -*-
"""Tkinter 主界面：登录管理 / 地址更新 / 地址核对 三个页签。"""

import os
import threading
import tkinter as tk
from datetime import datetime, timedelta
from queue import Empty
from tkinter import filedialog, messagebox, scrolledtext, simpledialog, ttk

import address_update, address_verify, browser, config, excel_export, store, update_records
import diagnosis, diagnosis_collect
from common import LOG_QUEUE, NOTIFY_QUEUE, STOP_EVENT
from common import TaskStoppedException, log, notify
from common import reset_stop, request_stop, set_scope, stop_event
from monitor import Monitor
from qn_client import QnSession
from qz_client import QzClient

STATUS_OK = "已登录"
STATUS_NO = "未登录"
STATUS_FAIL = "登录失败"
STATUS_UNCONFIGURED = "未配置"


def account_status(info: dict):
    """根据账号记录推断展示状态，返回 (文案, 标签)。

    已登录 -> 已登录；
    曾自动/手动重登失败 -> 登录失败（红）；
    其余（从未登录/普通离线） -> 未登录。
    """
    info = info or {}
    if info.get("login_ok"):
        return STATUS_OK, "ok"
    if info.get("login_fail"):
        return STATUS_FAIL, "no"
    return STATUS_NO, "no"


def qn_account_status(shop_item: dict, qn_accounts: dict):
    """千牛账号状态。

    - 店铺未绑定千牛账号，或绑定的账号尚未配置密码 -> 「未配置」；
    - 已配置账号密码 -> 复用 account_status（未登录 / 已登录 / 登录失败）。
    """
    qn = ((shop_item or {}).get("qn_account") or "").strip()
    if not qn:
        return STATUS_UNCONFIGURED, "muted"
    acc = (qn_accounts or {}).get(qn) or {}
    if not (acc.get("password") or "").strip():
        return STATUS_UNCONFIGURED, "muted"
    return account_status(acc)

# ---------- 配色 ----------
COLOR_BG = "#eef2f7"
COLOR_PANEL = "#ffffff"
COLOR_HEADER = "#0f172a"
COLOR_HEADER_SUB = "#93c5fd"
COLOR_PRIMARY = "#2563eb"
COLOR_PRIMARY_D = "#1d4ed8"
COLOR_DANGER = "#dc2626"
COLOR_DANGER_D = "#b91c1c"
COLOR_TEXT = "#1f2937"
COLOR_MUTED = "#64748b"
COLOR_BORDER = "#d7dee8"
# 勾选态：加深填充，和未勾选的空心方框形成明显对比
COLOR_CHECK_ON = "#2563eb"
# 鼠标点击行的高亮色（整行变红）
COLOR_ROW_MARK = "#fecaca"
COLOR_ROW_MARK_FG = "#7f1d1d"


def _make_check_img(fill):
    """生成 16×16 方形复选框图片：fill=None 为空心，否则内部填充指定颜色。"""
    img = tk.PhotoImage(width=16, height=16)
    img.put("#94a3b8", to=(0, 0, 16, 16))
    if fill:
        img.put(fill, to=(2, 2, 14, 14))
    else:
        for x in range(2, 14):
            for y in range(2, 14):
                img.transparency_set(x, y, True)
    return img


def setup_theme(root):
    """初始化 ttk 主题与字体，返回 (style, base_family, mono_family)。"""
    from tkinter import font as tkfont

    style = ttk.Style(root)
    for name in ("clam", "alt", "default"):
        try:
            style.theme_use(name)
            break
        except Exception:
            continue

    fams = set(tkfont.families())

    def pick(cands, fallback):
        for c in cands:
            if c in fams:
                return c
        return fallback

    base = pick(["PingFang SC", "Microsoft YaHei UI", "Microsoft YaHei",
                 "Noto Sans CJK SC", "Segoe UI", "Helvetica Neue"],
                tkfont.nametofont("TkDefaultFont").actual("family"))
    mono = pick(["Menlo", "Consolas", "Cascadia Mono", "DejaVu Sans Mono",
                 "Courier New"], "Courier")

    for nf in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
        try:
            tkfont.nametofont(nf).configure(family=base, size=11)
        except Exception:
            pass

    style.configure(".", background=COLOR_BG, foreground=COLOR_TEXT, font=(base, 11))
    style.configure("TFrame", background=COLOR_BG)
    style.configure("Card.TFrame", background=COLOR_PANEL)
    style.configure("TLabel", background=COLOR_BG, foreground=COLOR_TEXT)
    style.configure("Card.TLabel", background=COLOR_PANEL, foreground=COLOR_TEXT)
    style.configure("Muted.TLabel", background=COLOR_BG, foreground=COLOR_MUTED)
    style.configure("CardMuted.TLabel", background=COLOR_PANEL, foreground=COLOR_MUTED)

    # 分组卡片
    style.configure("TLabelframe", background=COLOR_BG, bordercolor=COLOR_BORDER,
                    relief="solid", borderwidth=1)
    style.configure("TLabelframe.Label", background=COLOR_BG, foreground=COLOR_PRIMARY,
                    font=(base, 11, "bold"))

    # 按钮
    style.configure("TButton", background="#e5ebf2", foreground=COLOR_TEXT,
                    padding=(12, 6), relief="flat", borderwidth=0, focusthickness=0)
    style.map("TButton",
              background=[("active", "#d5dde8"), ("pressed", "#c7d1de"),
                          ("disabled", "#eef1f5")],
              foreground=[("disabled", "#9aa4b2")])
    style.configure("Accent.TButton", background=COLOR_PRIMARY, foreground="#ffffff",
                    padding=(18, 7), font=(base, 11, "bold"))
    style.map("Accent.TButton",
              background=[("active", COLOR_PRIMARY_D), ("pressed", COLOR_PRIMARY_D),
                          ("disabled", "#a9c1f2")],
              foreground=[("disabled", "#ffffff")])
    style.configure("Danger.TButton", background=COLOR_DANGER, foreground="#ffffff",
                    padding=(18, 7), font=(base, 11, "bold"))
    style.map("Danger.TButton",
              background=[("active", COLOR_DANGER_D), ("pressed", COLOR_DANGER_D),
                          ("disabled", "#f2b0b0")])
    style.configure("HeaderGhost.TButton", background="#1e293b", foreground="#e2e8f0",
                    padding=(12, 6), relief="flat", borderwidth=0)
    style.map("HeaderGhost.TButton", background=[("active", "#334155")])

    # 记录区小按钮：白底细边框，视觉与输入框统一
    style.configure("Ghost.TButton", background="#ffffff", foreground="#334155",
                    bordercolor=COLOR_BORDER, lightcolor=COLOR_BORDER,
                    darkcolor=COLOR_BORDER, relief="solid", borderwidth=1,
                    padding=(12, 5), font=(base, 10))
    style.map("Ghost.TButton",
              background=[("active", "#eef2f7"), ("pressed", "#e2e8f0")],
              foreground=[("disabled", "#9aa4b2")])
    # 查询按钮：主色但不夸张
    style.configure("Query.TButton", background=COLOR_PRIMARY, foreground="#ffffff",
                    padding=(16, 5), font=(base, 10, "bold"))
    style.map("Query.TButton",
              background=[("active", COLOR_PRIMARY_D), ("pressed", COLOR_PRIMARY_D)])

    # 输入控件
    style.configure("TEntry", fieldbackground="#ffffff", bordercolor=COLOR_BORDER,
                    lightcolor=COLOR_BORDER, darkcolor=COLOR_BORDER, padding=4)
    style.configure("TCombobox", fieldbackground="#ffffff", background="#ffffff",
                    arrowcolor=COLOR_TEXT, padding=4, bordercolor=COLOR_BORDER)
    style.map("TCombobox", fieldbackground=[("readonly", "#ffffff")])
    style.configure("TMenubutton", background="#ffffff", foreground=COLOR_TEXT,
                    padding=(10, 5), relief="solid", borderwidth=1,
                    bordercolor=COLOR_BORDER)
    style.map("TMenubutton", background=[("active", "#f1f5f9")])

    # 页签
    style.configure("TNotebook", background=COLOR_BG, borderwidth=0)
    style.configure("TNotebook.Tab", background="#dde5ef", foreground=COLOR_MUTED,
                    padding=(22, 9), font=(base, 11, "bold"), borderwidth=0)
    style.map("TNotebook.Tab",
              background=[("selected", COLOR_PANEL)],
              foreground=[("selected", COLOR_PRIMARY)],
              # 选中/未选中保持完全相同的内边距，切换页签时尺寸不跳动
              padding=[("selected", (22, 9)), ("!selected", (22, 9))])

    # 表格
    style.configure("Treeview", background=COLOR_PANEL, fieldbackground=COLOR_PANEL,
                    foreground=COLOR_TEXT, rowheight=30, borderwidth=0, font=(base, 11))
    style.configure("Treeview.Heading", background="#f1f5f9", foreground="#334155",
                    relief="flat", font=(base, 11, "bold"), padding=(8, 8))
    style.map("Treeview.Heading", background=[("active", "#e2e8f0")])
    style.map("Treeview", background=[("selected", "#dbeafe")],
              foreground=[("selected", "#1e3a8a")])

    style.configure("TCheckbutton", background=COLOR_BG, foreground=COLOR_TEXT)
    # 顶部「定时监测」开关已移除：监测始终按「设置」中的间隔运行

    return style, base, mono



class MultiSelect:
    """支持多选的下拉控件（Menubutton + 复选菜单）。

    Tkinter 的 Combobox 只能单选，这里用 Menubutton 下拉一个带复选框的菜单，
    既保留「下拉」的交互形态，又支持多选。

        ms = MultiSelect(parent, width=22, on_change=callback)
        ms.widget().grid(...)          # 放到布局里
        ms.set_options(["a", "b"])     # 更新可选项（keep 保留已选）
        ms.get()                       # -> 已选列表
        ms.set(["a"])                  # 直接设置选中项
    """

    def __init__(self, parent, width=22, placeholder="请选择", on_change=None):
        self.placeholder = placeholder
        self.on_change = on_change
        self.options = []
        self.vars = {}
        self.mb = ttk.Menubutton(parent, width=width, text=placeholder)
        self.menu = tk.Menu(self.mb, tearoff=0)
        self.mb["menu"] = self.menu
        self._rebuild_menu()

    def widget(self):
        return self.mb

    def set_options(self, options, keep=True):
        selected = set(self.get()) if keep else set()
        self.options = [str(o) for o in options]
        self.vars = {o: tk.BooleanVar(value=o in selected) for o in self.options}
        self._rebuild_menu()
        self._update_text(notify=False)

    def _rebuild_menu(self):
        self.menu.delete(0, "end")
        if not self.options:
            self.menu.add_command(label="（暂无可选项）", state="disabled")
            return
        for o in self.options:
            self.menu.add_checkbutton(label=o, variable=self.vars[o],
                                      command=self._update_text)
        self.menu.add_separator()
        self.menu.add_command(label="全选", command=self._select_all)
        self.menu.add_command(label="清空", command=self._clear)

    def _select_all(self):
        for v in self.vars.values():
            v.set(True)
        self._update_text()

    def _clear(self):
        for v in self.vars.values():
            v.set(False)
        self._update_text()

    def get(self):
        return [o for o in self.options if self.vars.get(o) and self.vars[o].get()]

    def set(self, values):
        values = set(values or [])
        for o, v in self.vars.items():
            v.set(o in values)
        self._update_text()

    def _update_text(self, notify=True):
        sel = self.get()
        if not sel:
            text = self.placeholder
        elif len(sel) <= 2:
            text = "、".join(sel)
        else:
            text = f"已选 {len(sel)} 项"
        self.mb.config(text=text)
        if notify and self.on_change:
            try:
                self.on_change()
            except Exception:
                pass



class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title("雀手·千牛 多账号自动化工具")
        root.geometry("1320x900")
        root.minsize(1120, 760)
        root.configure(bg=COLOR_BG)
        root.protocol("WM_DELETE_WINDOW", self.on_close)

        self.style, self.base_family, self.mono_family = setup_theme(root)

        self.notebook = ttk.Notebook(root)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=14, pady=(10, 8))

        self.tab_login = ttk.Frame(self.notebook)
        self.tab_update = ttk.Frame(self.notebook)
        self.tab_verify = ttk.Frame(self.notebook)
        # 经营诊断明细：两个独立页签（新增模块，与既有三个页签隔离）
        self._diag = {}
        self.tab_fst_refund = ttk.Frame(self.notebook)
        self.tab_pickup = ttk.Frame(self.notebook)
        self.notebook.add(self.tab_login, text="登录管理")
        self.notebook.add(self.tab_update, text="地址更新")
        self.notebook.add(self.tab_verify, text="地址核对")
        self.notebook.add(self.tab_fst_refund, text="首次品退明细")
        self.notebook.add(self.tab_pickup, text="未及时揽收明细")

        self._build_login_tab()
        self._build_update_tab()
        self._build_verify_tab()
        self._build_records_panel()
        self._build_diagnosis_tab(diagnosis.MODULE_FST_REFUND, self.tab_fst_refund)
        self._build_diagnosis_tab(diagnosis.MODULE_PICKUP, self.tab_pickup)
        self._build_topbar()

        self.monitor = Monitor(on_change=self._safe_refresh)
        # 启动即执行「雀手登录 -> 千牛探活/登录」流程；该流程结束后才启动定时监测，
        # 避免启动登录与监测轮询并发重复登录/重复弹浏览器。
        self._closing = False
        self._last_status_sig = None

        try:
            removed = update_records.cleanup_expired()
            if removed:
                log(f"[*] 启动清理：删除 {removed} 条超期地址更新记录")
        except Exception as e:
            log(f"[!] 启动清理超期记录异常: {e}")

        self.refresh_qz_tree()
        self.refresh_shop_tree()
        self.refresh_update_combos()
        self.refresh_verify_filters()
        self.refresh_record_filters()
        self.query_update_records()
        self.query_verify()
        self.refresh_diagnosis_filters(diagnosis.MODULE_FST_REFUND)
        self.refresh_diagnosis_filters(diagnosis.MODULE_PICKUP)
        self.query_diagnosis(diagnosis.MODULE_FST_REFUND)
        self.query_diagnosis(diagnosis.MODULE_PICKUP)
        self.consume_log()
        self._startup_login_flow()
        self._status_ticker()

    # ==================== 顶部工具栏 ====================
    def _build_topbar(self):
        bar = tk.Frame(self.root, bg=COLOR_HEADER)
        bar.pack(fill=tk.X, before=self.notebook)
        inner = tk.Frame(bar, bg=COLOR_HEADER)
        inner.pack(fill=tk.X, padx=18, pady=12)
        tk.Label(inner, text="雀手 · 千牛", bg=COLOR_HEADER, fg="#ffffff",
                 font=(self.base_family, 18, "bold")).pack(side=tk.LEFT)
        tk.Label(inner, text="多账号自动化工具", bg=COLOR_HEADER,
                 fg=COLOR_HEADER_SUB, font=(self.base_family, 11)).pack(
            side=tk.LEFT, padx=(10, 0), pady=(7, 0))
        ttk.Button(inner, text="⚙  设置", command=self.open_settings,
                   style="HeaderGhost.TButton").pack(side=tk.RIGHT)

    def open_settings(self):
        SettingsDialog(self.root, on_saved=self._on_settings_saved)

    def _on_settings_saved(self):
        log("[*] 设置已更新（大模型配置将在下次地址核对时生效）")

    # ==================== 登录页签 ====================
    def _build_login_tab(self):
        f = self.tab_login

        qz_frame = ttk.LabelFrame(f, text="雀手账号", padding=12)
        qz_frame.pack(fill=tk.X, padx=14, pady=(6, 10))
        cols = ("账号", "状态", "更新时间", "店铺数")
        self.qz_tree = ttk.Treeview(qz_frame, columns=cols, show="headings", height=6)
        for c, w in zip(cols, (200, 90, 170, 80)):
            self.qz_tree.heading(c, text=c)
            self.qz_tree.column(c, width=w, anchor=tk.W)
        self.qz_tree.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.qz_tree.bind("<<TreeviewSelect>>", lambda e: self.refresh_shop_tree())

        btns = ttk.Frame(qz_frame)
        btns.pack(side=tk.RIGHT, fill=tk.Y, padx=(10, 0))
        for text, cmd in (
            ("添加账号", self.add_qz),
            ("删除账号", self.del_qz),
            ("登录选中", self.login_selected_qz),
            ("全部登录", self.login_all_qz),
            ("同步店铺", self.sync_shops),
        ):
            ttk.Button(btns, text=text, command=cmd, width=12).pack(pady=3)

        shop_frame = ttk.LabelFrame(f, text="店铺 / 千牛账号", padding=12)
        shop_frame.pack(fill=tk.BOTH, expand=True, padx=14, pady=(0, 12))
        cols2 = ("店铺名称", "shopId", "千牛账号", "千牛状态", "启用")
        tree_wrap = ttk.Frame(shop_frame)
        tree_wrap.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.shop_tree = ttk.Treeview(tree_wrap, columns=cols2, show="headings",
                                      height=10, selectmode="extended")
        for c, w in zip(cols2, (260, 130, 230, 90, 70)):
            self.shop_tree.heading(c, text=c)
            self.shop_tree.column(c, width=w, anchor=tk.W)
        vsb = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.shop_tree.yview)
        self.shop_tree.configure(yscrollcommand=vsb.set)
        self.shop_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)

        for tree in (self.qz_tree, self.shop_tree):
            tree.tag_configure("even", background=COLOR_PANEL)
            tree.tag_configure("odd", background="#f7fafc")
            tree.tag_configure("ok", foreground="#15803d")
            tree.tag_configure("no", foreground="#b91c1c")
            tree.tag_configure("muted", foreground=COLOR_MUTED)

        btns2 = ttk.Frame(shop_frame)
        btns2.pack(side=tk.RIGHT, fill=tk.Y, padx=(10, 0))
        for text, cmd in (
            ("配置千牛账号", self.configure_qn),
            ("登录/验证千牛", self.login_qn),
            ("删除店铺", self.remove_shop),
        ):
            ttk.Button(btns2, text=text, command=cmd, width=14).pack(pady=3)

    # ---------- 登录页签数据刷新 ----------
    def _selected_qz(self):
        sel = self.qz_tree.selection()
        return sel[0] if sel else ""

    def _selected_shop(self):
        sel = self.shop_tree.selection()
        return sel[0] if sel else ""

    def refresh_qz_tree(self):
        accounts = store.get_qz_accounts()
        shops = store.load_store().get("shops", {})
        keep = self._selected_qz()
        for i in self.qz_tree.get_children():
            self.qz_tree.delete(i)
        for idx, (qz, info) in enumerate(accounts.items()):
            status, tag = account_status(info)
            n = len(shops.get(qz, {}) or {})
            self.qz_tree.insert("", tk.END, iid=qz,
                                values=(qz, status, info.get("last_check", ""), n),
                                tags=("odd" if idx % 2 else "even", tag))
        if keep and self.qz_tree.exists(keep):
            self.qz_tree.selection_set(keep)

    def refresh_shop_tree(self):
        qz = self._selected_qz()
        keep = set(self.shop_tree.selection())
        for i in self.shop_tree.get_children():
            self.shop_tree.delete(i)
        if not qz:
            return
        shops = store.get_shops(qz)
        qn_accounts = store.get_qn_accounts()
        for idx, (name, item) in enumerate(shops.items()):
            qn = item.get("qn_account", "")
            qn_status, tag = qn_account_status(item, qn_accounts)
            self.shop_tree.insert("", tk.END, iid=name,
                                  values=(name, item.get("shopId", ""), qn, qn_status,
                                          "是" if item.get("enabled", True) else "否"),
                                  tags=("odd" if idx % 2 else "even", tag))
        # 重建后恢复原有选中项，避免定时刷新打断用户多选
        to_sel = [n for n in keep if self.shop_tree.exists(n)]
        if to_sel:
            self.shop_tree.selection_set(to_sel)

    def _safe_refresh(self):
        try:
            self.root.after(0, self._do_refresh)
        except Exception:
            pass

    def _do_refresh(self):
        self.refresh_qz_tree()
        self.refresh_shop_tree()

    # ---------- 实时状态显示 ----------
    def _status_signature(self):
        """账号/店铺状态签名；仅当状态变化时才重建表格，避免频繁刷新打断操作。"""
        data = store.load_store()
        accounts = data.get("qz_accounts", {}) or {}
        qn_accounts = data.get("qn_accounts", {}) or {}
        shops = data.get("shops", {}) or {}
        parts = []
        for qz, info in accounts.items():
            st, _ = account_status(info)
            parts.append(("qz", qz, st, info.get("last_check", "")))
        sel = self._selected_qz()
        for name, item in (shops.get(sel, {}) or {}).items():
            st, _ = qn_account_status(item, qn_accounts)
            parts.append(("shop", sel, name, st, item.get("shopId", "")))
        return tuple(parts)

    def _status_ticker(self):
        """定期对比状态签名，变化时刷新一次，实现登录状态「实时」显示。"""
        if self._closing:
            return
        try:
            sig = self._status_signature()
            if sig != self._last_status_sig:
                self._last_status_sig = sig
                self.refresh_qz_tree()
                self.refresh_shop_tree()
        except Exception:
            pass
        try:
            self.root.after(2500, self._status_ticker)
        except Exception:
            pass

    # ---------- 启动登录流程 ----------
    def _startup_login_flow(self):
        """程序启动时执行一次：

        1) 对所有已配置密码的雀手账号做一次真实登录；失败弹提示并标记“登录失败”；
        2) 登录成功的雀手账号，对其店铺绑定的、已配置账号密码的千牛账号：
           有 Cookie 先只读探活——未过期直接显示已登录，过期则临时弹浏览器登录；
           无 Cookie 则直接临时弹浏览器登录。
        该流程结束后再启动定时监测。
        """
        def work():
            try:
                accounts = store.get_qz_accounts()
                if not accounts:
                    log("[启动] 未配置雀手账号，跳过自动登录")
                    return
                for qz, acc in list(accounts.items()):
                    if self._closing:
                        return
                    pwd = ((acc or {}).get("password") or "").strip()
                    if not pwd:
                        store.set_qz_status(qz, False)
                        log(f"[启动] 雀手 {qz} 未配置密码，标记未登录")
                        self._safe_refresh()
                        continue
                    if not self._startup_login_qz(qz, pwd):
                        continue
                    self._startup_login_qn_for_qz(qz)
            finally:
                self._safe_refresh()
                if not self._closing:
                    try:
                        self.refresh_shop_filter_combos()
                    except Exception:
                        pass
                    try:
                        self.monitor.start()
                        log("[启动] 初始登录流程完成，已启动定时监测")
                    except Exception as e:
                        log(f"[!] 启动定时监测失败: {e}")
        self._bg(work)

    def _startup_login_qz(self, qz: str, pwd: str) -> bool:
        from common import qz_login_begin, qz_login_end, qz_login_wait
        log(f"[启动] 雀手登录：{qz}")
        # 与监测/业务自愈/手动登录共用同一套「统一登录源」（qz_login_*）：
        # 同一账号同一时刻只允许一个登录执行者，后到者复用其写回的 Cookie 快照。
        if not qz_login_begin(qz):
            log(f"[启动] 雀手 {qz} 已有登录在途，等待其完成后复用 Cookie...")
            if not qz_login_wait(qz):
                log(f"[!] 雀手 {qz} 等待在途登录超时")
                self._safe_refresh()
                return False
            ok = bool((store.get_qz_accounts().get(qz, {}) or {}).get("cookies"))
            log(f"[+] 雀手 {qz} 已复用进行中登录完成后的 Cookie" if ok
                else f"[!] 雀手 {qz} 在途登录结束后仍未取得可用 Cookie")
            self._safe_refresh()
            return ok
        try:
            client = QzClient()
            try:
                ok = client.login(qz, pwd)
            except TaskStoppedException:
                raise
            except Exception as e:
                ok = False
                log(f"[!] 雀手 {qz} 登录异常: {e}")
                client.last_error = f"登录异常：{e}"
            if ok:
                store.set_qz_cookies(qz, client.session.cookies.get_dict(), True)
                log(f"[+] 雀手 {qz} 启动登录成功")
            else:
                reason = client.last_error or "账号或密码错误"
                store.set_qz_status(qz, False, error=reason)
                log(f"[!] 雀手 {qz} 启动登录失败（{reason}）")
                notify("登录失败", f"雀手  {qz}：{reason}\n请检查账号/密码或稍后重试。")
        finally:
            qz_login_end(qz)
        self._safe_refresh()
        return ok

    def _startup_login_qn_for_qz(self, qz: str):
        chrome = store.get_settings().get("chrome_path", "")
        shops = store.get_shops(qz)
        done = set()
        for name, item in shops.items():
            if self._closing:
                return
            qn = ((item or {}).get("qn_account") or "").strip()
            if not qn or qn in done:
                continue
            acc = store.get_qn_accounts().get(qn) or {}
            pwd = (acc.get("password") or "").strip()
            if not pwd:
                # 未配置千牛账号密码：状态显示「未配置」，不做登录
                continue
            done.add(qn)
            self._startup_login_one_qn(qn, pwd, chrome)
            self._safe_refresh()

    def _startup_login_one_qn(self, qn: str, pwd: str, chrome: str):
        from common import qn_login_begin, qn_login_end
        # 同账号去重：启动登录与手动「登录/验证千牛」/监测重登可能同时决定为该账号
        # 开浏览器，BROWSER_LOCK 只能串行，仍会前后开两次窗、重复走一遍账号密码登录。
        # 后到者直接跳过，复用先到者刚刚保存的 Cookie。
        if not qn_login_begin(qn):
            log(f"[启动] 千牛 {qn} 已有登录/验证在途，跳过本次重复登录")
            return
        try:
            acc = store.get_qn_accounts().get(qn) or {}
            cookies = acc.get("cookies") or []
            if cookies:
                try:
                    sess = QnSession(qn)
                    alive = sess.probe(allow_verify=False)
                except TaskStoppedException:
                    raise
                except Exception as e:
                    log(f"[启动] 千牛 {qn} 探活异常: {e}")
                    alive = False
                if alive:
                    store.set_qn_status(qn, True)
                    log(f"[+] 千牛 {qn} Cookie 未过期，已登录")
                    return
                log(f"[*] 千牛 {qn} Cookie 已过期，临时打开浏览器登录...")
                ok = self._open_browser_login_qn(qn, pwd, chrome, seed=cookies)
            else:
                log(f"[*] 千牛 {qn} 无 Cookie，临时打开浏览器登录...")
                ok = self._open_browser_login_qn(qn, pwd, chrome, seed=None)
            if ok:
                store.set_qn_status(qn, True)
                log(f"[+] 千牛 {qn} 启动登录完成，已登录")
            else:
                reason = "启动自动登录未成功（超时、账号密码错误或被风控拒绝）"
                store.set_qn_status(qn, False, error=reason)
                log(f"[!] 千牛 {qn} 启动登录未成功")
                notify("登录失败", f"千牛  {qn}：{reason}")
        finally:
            qn_login_end(qn)

    def _open_browser_login_qn(self, qn: str, pwd: str, chrome: str, seed):
        try:
            return bool(browser.verify_account(
                qn, pwd, chrome, wait_timeout=0, seed_cookies=seed,
                start_url=config.DEFAULT_VERIFY_URL,
                seed_provider=lambda: (store.get_qn_accounts().get(qn, {}) or {}).get("cookies", []) or []))
        except TaskStoppedException:
            raise
        except Exception as e:
            log(f"[!] 千牛 {qn} 浏览器登录异常: {e}")
            return False

    def _flush_notifications(self):
        """弹出后台线程投递的提示；同一批合并成一个弹窗，避免连续弹多个框。"""
        msgs = []
        try:
            while True:
                msgs.append(NOTIFY_QUEUE.get_nowait())
        except Empty:
            pass
        if not msgs:
            return
        body = "\n\n".join(m[1] for m in msgs)
        try:
            messagebox.showwarning(msgs[0][0], body)
        except Exception:
            pass
        log("[!] 已弹出登录失败提示：" + "；".join(
            m[1].replace("\n", " ") for m in msgs))

    # ---------- 账号/店铺操作 ----------
    def add_qz(self):
        acc = simpledialog.askstring("添加雀手账号", "雀手账号：", parent=self.root)
        if not acc:
            return
        pwd = simpledialog.askstring("添加雀手账号", "密码：", show="*", parent=self.root)
        if pwd is None:
            return
        store.set_qz_password(acc.strip(), pwd.strip())
        self.refresh_qz_tree()
        self.refresh_shop_filter_combos()

    def del_qz(self):
        qz = self._selected_qz()
        if not qz:
            return
        if not messagebox.askyesno("确认", f"删除雀手账号 {qz} 及其店铺配置？"):
            return
        store.remove_qz(qz)
        self.refresh_qz_tree()
        self.refresh_shop_tree()
        self.refresh_shop_filter_combos()

    def login_selected_qz(self):
        qz = self._selected_qz()
        if qz:
            self._login_qz_bg([qz])

    def login_all_qz(self):
        qz_list = list(store.get_qz_accounts().keys())
        if qz_list:
            self._login_qz_bg(qz_list)

    def _login_qz_bg(self, qz_list):
        from common import qz_login_begin, qz_login_end, qz_login_wait

        def work():
            for qz in qz_list:
                pwd = (store.get_qz_accounts().get(qz, {}) or {}).get("password", "")
                if not pwd:
                    log(f"[!] 雀手账号 {qz} 无密码，跳过")
                    continue
                # 手动登录与监测/业务自愈/启动登录共用「统一登录源」：已有在途登录时
                # 不再重复登录，等待其完成后直接复用写回的 Cookie 快照。
                if not qz_login_begin(qz):
                    log(f"[*] 雀手 {qz} 已有登录在途，等待其完成后复用 Cookie...")
                    if not qz_login_wait(qz):
                        log(f"[!] 雀手 {qz} 等待在途登录超时")
                        continue
                    if (store.get_qz_accounts().get(qz, {}) or {}).get("cookies"):
                        log(f"[+] 雀手 {qz} 已复用进行中登录完成后的 Cookie")
                    else:
                        log(f"[!] 雀手 {qz} 在途登录结束后仍未取得可用 Cookie")
                    continue
                try:
                    log(f"[*] 雀手登录：{qz}")
                    client = QzClient()
                    ok = client.login(qz, pwd)
                    if ok:
                        store.set_qz_cookies(qz, client.session.cookies.get_dict(), True)
                    else:
                        reason = client.last_error or "账号或密码错误"
                        store.set_qz_status(qz, False, error=reason)
                        notify("登录失败",
                               f"雀手  {qz}：{reason}\n请检查账号/密码或稍后重试。")
                finally:
                    qz_login_end(qz)
        self._bg(work, self._refresh_after_qz_login)

    def _refresh_after_qz_login(self):
        self._do_refresh()
        self.refresh_shop_filter_combos()

    def sync_shops(self):
        qz = self._selected_qz()
        if not qz:
            return

        def work():
            client = QzClient.from_store(qz)
            users = client.get_relation_users()
            if users is None:
                log("[!] 同步店铺失败，请先登录雀手账号")
                return
            for u in users:
                name = u.get("shopName")
                sid = u.get("shopId")
                if name:
                    store.upsert_shop(qz, name, shop_id=str(sid) if sid else "")
            log(f"[+] 已同步 {qz} 的 {len(users)} 家店铺")
        self._bg(work, self._refresh_after_shop_config)

    def _refresh_after_shop_config(self):
        """店铺配置变化后同步刷新各页签的账号/店铺下拉。"""
        self.refresh_shop_tree()
        self.refresh_shop_filter_combos()

    def refresh_shop_filter_combos(self):
        """统一刷新所有页签的「雀手账号 / 店铺」下拉。

        账号登录态或店铺配置变化后必须调用，避免某些页签仍停留在旧列表
        （例如登录/同步店铺/配置千牛后，「地址核对」及「记录查询」的店铺下拉
        看不到新店铺）。refresh_update_combos / refresh_verify_filters /
        refresh_record_filters 内部各自联动其账号下的店铺下拉，
        refresh_diagnosis_filters_all 覆盖两个明细页签。
        """
        self.refresh_update_combos()
        self.refresh_verify_filters()
        self.refresh_record_filters()
        self.refresh_diagnosis_filters_all()

    def add_shop_manual(self):
        qz = self._selected_qz()
        if not qz:
            messagebox.showinfo("提示", "请先选择一个雀手账号")
            return
        name = simpledialog.askstring("手动添加店铺", "店铺名称：", parent=self.root)
        if not name:
            return
        sid = simpledialog.askstring("手动添加店铺", "shopId（可留空，之后点【同步店铺】补全）", parent=self.root)
        store.upsert_shop(qz, name.strip(), shop_id=(sid or "").strip())
        self._refresh_after_shop_config()

    def configure_qn(self):
        qz, shop = self._selected_qz(), self._selected_shop()
        if not (qz and shop):
            messagebox.showinfo("提示", "请先选择店铺")
            return
        qn = simpledialog.askstring("配置千牛账号", "千牛账号（店铺:子账号）：", parent=self.root)
        if not qn:
            return
        pwd = simpledialog.askstring("配置千牛账号", "千牛密码：", show="*", parent=self.root)
        if pwd is None:
            # 用户取消：不要用空密码覆盖已保存的密码
            return
        store.set_qn_account(qn.strip(), pwd.strip())
        store.upsert_shop(qz, shop, qn_account=qn.strip())
        self._refresh_after_shop_config()

    def login_qn(self):
        """按选中店铺顺序，逐个登录其绑定的千牛账号（可多选，串行执行）。"""
        qz = self._selected_qz()
        shops = list(self.shop_tree.selection())
        if not (qz and shops):
            messagebox.showinfo("提示", "请先在「店铺 / 千牛账号」中选中店铺（可多选）")
            return
        shop_items = store.get_shops(qz)
        qns = []
        for name in shops:
            qn = ((shop_items.get(name) or {}).get("qn_account") or "").strip()
            # 多个店铺可能绑定同一个千牛账号，去重后只登录一次
            if qn and qn not in qns:
                qns.append(qn)
        if not qns:
            messagebox.showinfo("提示", "所选店铺未配置千牛账号")
            return
        self._qn_login_bg(qns, "登录/验证千牛")

    def _qn_login_bg(self, qn_list, purpose):
        """串行批量登录：同一时刻只保留一个浏览器，一个登录完自动关闭再开下一个。"""
        if isinstance(qn_list, str):
            qn_list = [qn_list]
        chrome = store.get_settings().get("chrome_path", "")
        from common import qn_login_begin, qn_login_end

        def work():
            total = len(qn_list)
            for idx, qn in enumerate(qn_list, 1):
                if STOP_EVENT.is_set():
                    log("[!] 已停止，剩余千牛账号不再登录")
                    return
                # 同账号去重：启动登录 / 监测重登可能正在为同一账号开窗。此处的请求
                # 若直接排队等 BROWSER_LOCK，会在前者成功后立刻再开一次窗，并且用的
                # 是排队前读到的旧 Cookie 快照（可能为空），表现为「刚登录成功关闭
                # 浏览器，马上又弹一次账号密码登录」。后到者直接跳过即可。
                if not qn_login_begin(qn):
                    log(f"[*] ({idx}/{total}) 千牛 {qn} 已有登录/验证在途，跳过本次重复登录")
                    continue
                try:
                    acc = store.get_qn_accounts().get(qn, {}) or {}
                    pwd = acc.get("password", "")
                    # 只注入本账号自己的 Cookie 快照；浏览器是一次性空 Profile（无痕），
                    # 用完即删，因此账号之间不会串登录态。快照通过 seed_provider 在
                    # 真正拿到浏览器锁后再读取，确保用的是最新一份。
                    seed = acc.get("cookies", []) or []
                    log(f"[*] ({idx}/{total}) {purpose}：{qn}")
                    # open_and_login 内部持有 BROWSER_LOCK，保证同一时刻只有一个浏览器；
                    # 结束时无论成功失败都会关闭浏览器并删除临时 Profile。
                    cookies = browser.open_and_login(
                        qn, pwd, chrome, purpose=purpose, seed_cookies=seed,
                        seed_provider=lambda q=qn: (
                            store.get_qn_accounts().get(q, {}) or {}).get("cookies", []) or [])
                    if not cookies:
                        # 成功时 open_and_login 内部已回写 Cookie(login_ok=True)；失败则标记
                        reason = "登录/验证未成功（超时、账号密码错误或被风控拒绝）"
                        store.set_qn_status(qn, False, error=reason)
                        notify("登录失败", f"千牛  {qn}：{reason}")
                    else:
                        log(f"[+] ({idx}/{total}) {qn} 登录完成，浏览器已关闭")
                finally:
                    qn_login_end(qn)
        self._bg(work, self._refresh_after_qn_login)

    def _refresh_after_qn_login(self):
        self.refresh_shop_tree()
        self.refresh_shop_filter_combos()

    def toggle_shop(self):
        qz, shop = self._selected_qz(), self._selected_shop()
        if not (qz and shop):
            return
        item = store.get_shops(qz).get(shop, {})
        new_enabled = not item.get("enabled", True)
        store.upsert_shop(qz, shop, enabled=new_enabled)
        self.refresh_shop_tree()
        self.refresh_shop_filter_combos()

    def remove_shop(self):
        qz, shop = self._selected_qz(), self._selected_shop()
        if not (qz and shop):
            return
        if not messagebox.askyesno("确认", f"删除店铺 {shop}？"):
            return
        store.remove_shop(qz, shop)
        self.refresh_shop_tree()
        self.refresh_shop_filter_combos()

    # ==================== 地址更新页签 ====================
    def _build_update_tab(self):
        f = self.tab_update
        ctrl = ttk.LabelFrame(f, text="执行配置", padding=(14, 10))
        ctrl.pack(fill=tk.X, padx=14, pady=(8, 6))

        # 第一行：雀手账号 / 店铺
        ttk.Label(ctrl, text="雀手账号").grid(row=0, column=0, sticky=tk.E, padx=(4, 6), pady=4)
        self.up_qz = MultiSelect(ctrl, width=22, placeholder="请选择已登录账号（可多选）",
                                 on_change=self._refresh_update_shops)
        self.up_qz.widget().grid(row=0, column=1, sticky=tk.W, padx=(0, 18))

        ttk.Label(ctrl, text="店铺").grid(row=0, column=2, sticky=tk.E, padx=(4, 6), pady=4)
        self.up_shop = MultiSelect(ctrl, width=28, placeholder="请选择店铺（可多选）")
        self.up_shop.widget().grid(row=0, column=3, sticky=tk.W)

        # 第二行：日期范围 / 执行间隔 / 操作按钮（同一行，减少纵向占用）
        ttk.Label(ctrl, text="开始日期").grid(row=1, column=0, sticky=tk.E, padx=(4, 6), pady=4)
        self.up_start = ttk.Entry(ctrl, width=12)
        self.up_start.grid(row=1, column=1, sticky=tk.W, padx=(0, 8))

        ttk.Label(ctrl, text="结束日期").grid(row=1, column=2, sticky=tk.E, padx=(4, 6), pady=4)
        row2 = ttk.Frame(ctrl)
        row2.grid(row=1, column=3, sticky=tk.W)
        self.up_end = ttk.Entry(row2, width=12)
        self.up_end.pack(side=tk.LEFT)
        ttk.Label(row2, text="执行间隔（分钟）").pack(side=tk.LEFT, padx=(18, 6))
        self.up_interval = ttk.Entry(row2, width=8)
        self.up_interval.insert(0, "60")
        self.up_interval.pack(side=tk.LEFT)
        self.up_start_btn = ttk.Button(row2, text="▶  开始执行", command=self.start_update,
                                       style="Accent.TButton")
        self.up_start_btn.pack(side=tk.LEFT, padx=(18, 8))
        self.up_stop_btn = ttk.Button(row2, text="■  停止执行", command=self.stop_update,
                                      style="Danger.TButton", state=tk.DISABLED)
        self.up_stop_btn.pack(side=tk.LEFT)

        # 每轮执行状态提示（进行中 / 本轮完成 / 已停止），与地址核对模块同范式
        self.up_status = tk.Label(ctrl, text="", fg=COLOR_MUTED, anchor=tk.W,
                                  justify=tk.LEFT, bg=COLOR_BG)
        self.up_status.grid(row=2, column=0, columnspan=4, padx=6, pady=(0, 4), sticky=tk.W)

        now = datetime.now()
        self.up_start.insert(0, (now - timedelta(days=15)).strftime("%Y-%m-%d"))
        self.up_end.insert(0, now.strftime("%Y-%m-%d"))

        # ttk.Label(f, text="说明：运行日志按天保存于项目 log/ 目录（app_日期.log）。",
        #           style="Muted.TLabel").pack(anchor=tk.W, padx=18, pady=(0, 4))
        ttk.Label(f, text="",
                  style="Muted.TLabel").pack(anchor=tk.W, padx=18, pady=(0, 4))

    def refresh_update_combos(self):
        # 仅列出登录模块中已登录的雀手账号
        logged = list(store.get_logged_in_qz_accounts().keys())
        self.up_qz.set_options(logged)
        self._refresh_update_shops()

    def _refresh_update_shops(self):
        # 店铺只列所选雀手账号下、且千牛账号已登录的店铺
        qzs = self.up_qz.get()
        data = store.load_store()
        qn_accounts = store.get_qn_accounts()
        shops = []
        for q in qzs:
            for name, item in (data.get("shops", {}).get(q, {}) or {}).items():
                qn = (item.get("qn_account") or "").strip()
                if qn and qn_accounts.get(qn, {}).get("login_ok") and name not in shops:
                    shops.append(name)
        self.up_shop.set_options(shops)

    def _build_pairs(self):
        qzs = self.up_qz.get()
        shop_sel = set(self.up_shop.get())
        data = store.load_store()
        qn_accounts = store.get_qn_accounts()
        pairs = []
        for q in qzs:
            for name, item in (data.get("shops", {}).get(q, {}) or {}).items():
                if shop_sel and name not in shop_sel:
                    continue
                qn = (item.get("qn_account") or "").strip()
                if qn and qn_accounts.get(qn, {}).get("login_ok"):
                    pairs.append((q, name))
        return pairs

    def start_update(self):
        # 防重入：上一轮 worker 尚未退出时不允许重复启动
        if getattr(self, "_update_running", False):
            return
        reset_stop("update")
        if not self.up_shop.get():
            messagebox.showinfo("提示", "请先在【店铺】中选择要处理的店铺（只处理选中的店铺）")
            return
        pairs = self._build_pairs()
        if not pairs:
            messagebox.showinfo("提示", "没有可执行的「已配置千牛账号」的店铺")
            return
        start = self.up_start.get().strip()
        end = self.up_end.get().strip()
        try:
            interval = max(1, int(self.up_interval.get().strip()))
        except Exception:
            interval = 60
        self._update_running = True
        self.up_start_btn.config(state=tk.DISABLED)
        self.up_stop_btn.config(state=tk.NORMAL)
        self._set_update_status("正在更新…", COLOR_MUTED)

        def work():
            set_scope("update")
            upd_ev = stop_event("update")
            s_start = f"{start} 00:00"
            s_end = f"{end} 23:59"
            round_no = 0
            end_text, end_fg = "已停止", COLOR_MUTED
            try:
                while not (upd_ev.is_set() or STOP_EVENT.is_set()):
                    round_no += 1
                    log(f"\n[更新] [*] 开始地址更新（第 {round_no} 轮）：{start} ~ {end}，"
                        f"共 {len(pairs)} 个店铺")
                    self.root.after(0, lambda n=round_no, m=len(pairs):
                                    self._set_update_status(
                                        f"正在更新（第 {n} 轮，共 {m} 个店铺）…", "#666"))
                    try:
                        total_s, total_f = address_update.run(pairs, s_start, s_end)
                    except TaskStoppedException:
                        end_text, end_fg = "已停止", "#c00"
                        log("[更新] [*] 地址更新本轮已被用户停止")
                        break
                    except Exception as e:
                        # 不静默吞异常：记录异常与堆栈，并在界面给出可见提示
                        log(f"[更新] [!] 地址更新本轮执行异常: {e}")
                        import traceback
                        log(traceback.format_exc())
                        end_text, end_fg = f"✗ 更新异常：{e}", "#c00"
                        break
                    if upd_ev.is_set() or STOP_EVENT.is_set():
                        end_text, end_fg = "已停止", "#c00"
                        break
                    self.root.after(0, lambda n=round_no, s=total_s, f=total_f:
                                    self._set_update_status(
                                        f"✓ 第 {n} 轮完成：成功 {s} | 失败 {f}，"
                                        f"{interval} 分钟后再次执行", "#0a7a2f"))
                    log(f"[更新] [*] 第 {round_no} 轮完成：成功 {total_s} | 失败 {total_f}，"
                        f"{interval} 分钟后再次执行...")
                    # 每轮结束后刷新「更新记录」表格与店铺下拉，无需手动点「查询」
                    self.root.after(0, self.query_update_records)
                    # 分钟级等待，期间每秒检查停止信号
                    for _ in range(interval * 60):
                        if upd_ev.wait(1) or STOP_EVENT.is_set():
                            end_text, end_fg = "已停止", "#c00"
                            break
            finally:
                # 无论正常结束、被停止还是异常，都必须恢复按钮状态，避免界面卡死
                self.root.after(0, lambda t=end_text, c=end_fg:
                                self._update_finished(t, c))
        self._bg(work, None)

    def _set_update_status(self, text: str, fg: str = COLOR_MUTED):
        try:
            self.up_status.config(text=text, fg=fg)
        except Exception:
            pass

    def _update_finished(self, text: str = None, fg: str = None):
        self._update_running = False
        self.up_start_btn.config(state=tk.NORMAL)
        self.up_stop_btn.config(state=tk.DISABLED)
        self._set_update_status(text or "已停止", fg or COLOR_MUTED)
        log("[*] 地址更新任务已停止")

    def stop_update(self):
        request_stop("update")
        # 先只置停止信号并禁用“停止”按钮；开始按钮保持禁用，待 worker 真正退出后
        # 由 _update_finished 统一恢复，避免上一轮还在收尾时被重复启动。
        self.up_stop_btn.config(state=tk.DISABLED)
        self._set_update_status("正在停止…（当前请求完成后退回）", "#c00")

    # ==================== 地址核对页签 ====================
    V_COLS = ("店铺名称", "订单号", "寄回地址", "退货地址",
              "核对结果", "备注内容", "回读结果", "核对时间", "审核状态")

    def _build_verify_tab(self):
        f = self.tab_verify

        run = ttk.LabelFrame(f, text="执行配置", padding=(14, 10))
        run.pack(fill=tk.X, padx=14, pady=(8, 6))

        # 第一行：雀手账号 / 店铺
        ttk.Label(run, text="雀手账号").grid(row=0, column=0, sticky=tk.E, padx=(4, 6), pady=4)
        self.ve_qz = MultiSelect(run, width=22, placeholder="请选择已登录账号（可多选）",
                                 on_change=self._refresh_verify_shops)
        self.ve_qz.widget().grid(row=0, column=1, sticky=tk.W, padx=(0, 18))
        ttk.Label(run, text="店铺").grid(row=0, column=2, sticky=tk.E, padx=(4, 6), pady=4)
        self.ve_shop = MultiSelect(run, width=28, placeholder="请选择店铺（可多选）")
        self.ve_shop.widget().grid(row=0, column=3, sticky=tk.W)

        # 第二行：开始日期 / 结束日期 + 执行间隔 + 操作按钮
        ttk.Label(run, text="开始日期").grid(row=1, column=0, sticky=tk.E, padx=(4, 6), pady=4)
        self.ve_start = ttk.Entry(run, width=12)
        self.ve_start.grid(row=1, column=1, sticky=tk.W, padx=(0, 8))
        ttk.Label(run, text="结束日期").grid(row=1, column=2, sticky=tk.E, padx=(4, 6), pady=4)
        row2 = ttk.Frame(run)
        row2.grid(row=1, column=3, sticky=tk.W)
        self.ve_end = ttk.Entry(row2, width=12)
        self.ve_end.pack(side=tk.LEFT)
        ttk.Label(row2, text="执行间隔（分钟）").pack(side=tk.LEFT, padx=(18, 6))
        self.ve_interval = ttk.Entry(row2, width=8)
        self.ve_interval.insert(0, "60")
        self.ve_interval.pack(side=tk.LEFT)
        self.ve_start_btn = ttk.Button(row2, text="▶  开始核对",
                                       command=self.start_verify, style="Accent.TButton")
        self.ve_start_btn.pack(side=tk.LEFT, padx=(18, 8))
        self.ve_stop_btn = ttk.Button(row2, text="■  停止核对", command=self.stop_verify,
                                      style="Danger.TButton", state=tk.DISABLED)
        self.ve_stop_btn.pack(side=tk.LEFT)

        # 最近一次运行的错误/状态提示（大模型异常在此可见）
        self.ve_status = tk.Label(run, text="", fg=COLOR_MUTED, anchor=tk.W,
                                  justify=tk.LEFT, bg=COLOR_BG)
        self.ve_status.grid(row=2, column=0, columnspan=4, padx=6, pady=(0, 4), sticky=tk.W)

        now = datetime.now()
        self.ve_start.insert(0, (now - timedelta(days=15)).strftime("%Y-%m-%d"))
        self.ve_end.insert(0, now.strftime("%Y-%m-%d"))

        # ttk.Label(f, text="说明：比对商家订单寄回地址(address) 与上家订单退货地址(refundInfoAddress)；"
        #                   "已核对过的订单会自动跳过，不会重复调用大模型；一致则更新处理备注=1；"
        #                   "大模型统一使用右上角「⚙ 设置」中的配置；运行日志按天保存于项目 log/ 目录。",
        #           style="Muted.TLabel").pack(anchor=tk.W, padx=18, pady=(0, 4))

        ttk.Label(f, text="",
                  style="Muted.TLabel").pack(anchor=tk.W, padx=18, pady=(0, 4))

        # ---------- 核对记录 · 查询过滤 ----------
        filt = ttk.LabelFrame(f, text="核对记录 · 查询过滤", padding=(14, 10))
        filt.pack(fill=tk.X, padx=14, pady=(2, 6))
        for col in (1, 3, 5):
            filt.columnconfigure(col, weight=1, uniform="vrcol")

        def _lab(text, row, col):
            ttk.Label(filt, text=text, width=8, anchor=tk.E).grid(
                row=row, column=col, padx=(4, 8), pady=4, sticky=tk.E)

        # 第一行：店铺名称 / 核对结果 / 审核状态（已去掉雀手账号过滤）
        _lab("店铺名称", 0, 0)
        self.vf_shop = ttk.Combobox(filt, state="readonly",
                                    values=["全部"])
        self.vf_shop.set("全部")
        self.vf_shop.grid(row=0, column=1, padx=(0, 24), pady=4, sticky=tk.EW)
        _lab("核对结果", 0, 2)
        self.vf_result = ttk.Combobox(filt, state="readonly",
                                      values=["全部", "一致", "不一致"])
        self.vf_result.set("全部")
        self.vf_result.grid(row=0, column=3, padx=(0, 24), pady=4, sticky=tk.EW)
        _lab("审核状态", 0, 4)
        self.vf_review = ttk.Combobox(filt, state="readonly",
                                      values=[t for t, _ in self.REVIEW_FILTER])
        self.vf_review.set("全部")
        self.vf_review.grid(row=0, column=5, pady=4, sticky=tk.EW)

        # 第二行：核对时间 / 订单号
        _lab("核对时间", 1, 0)
        self.vf_time = ttk.Combobox(filt, state="readonly",
                                    values=["全部", "今日", "昨日", "7天", "30天"])
        self.vf_time.set("全部")
        self.vf_time.grid(row=1, column=1, padx=(0, 24), pady=4, sticky=tk.EW)
        _lab("订单号", 1, 2)
        self.vf_tid = ttk.Entry(filt)
        self.vf_tid.grid(row=1, column=3, padx=(0, 24), pady=4, sticky=tk.EW)
        _lab("备注内容", 1, 4)
        # 备注内容：可选「全部 / 无备注 / 有备注」，也可直接输入关键字做模糊搜索
        self.vf_memo = ttk.Combobox(
            filt, values=address_verify.MEMO_FILTER_OPTIONS, state="normal")
        self.vf_memo.set(address_verify.MEMO_FILTER_ALL)
        self.vf_memo.grid(row=1, column=5, pady=4, sticky=tk.EW)
        self.vf_memo.bind("<Return>", lambda _e: self.reset_and_query_verify())

        # 第三行：回读结果（下拉过滤）
        _lab("回读结果", 2, 0)
        self.vf_readback = ttk.Combobox(
            filt, state="readonly",
            values=address_verify.READBACK_FILTER_OPTIONS)
        self.vf_readback.set(address_verify.READBACK_FILTER_ALL)
        self.vf_readback.grid(row=2, column=1, padx=(0, 24), pady=4, sticky=tk.EW)

        # 第四行：左侧批量审核按钮，右侧查询按钮
        btn_row = ttk.Frame(filt)
        btn_row.grid(row=3, column=0, columnspan=6, pady=(8, 0), sticky=tk.EW)
        ttk.Button(btn_row, text="批量通过", command=self.verify_batch_approve,
                   style="Accent.TButton").pack(side=tk.LEFT)
        ttk.Button(btn_row, text="批量驳回", command=self.verify_batch_reject,
                   style="Danger.TButton").pack(side=tk.LEFT, padx=(10, 0))
        ttk.Button(btn_row, text="查 询", command=self.reset_and_query_verify,
                   style="Query.TButton").pack(side=tk.RIGHT)
        ttk.Button(btn_row, text="导出 Excel", command=self.export_verify_records,
                   style="Ghost.TButton").pack(side=tk.RIGHT, padx=(0, 8))

        # ---------- 分页条（先于表格 pack 到底部，避免被裁切） ----------
        pager = ttk.Frame(f)
        pager.pack(side=tk.BOTTOM, fill=tk.X, padx=14, pady=(2, 10))
        # 每页条数下拉（默认 10 条/页）
        self.v_page_size = self.DEFAULT_PAGE_SIZE
        self.v_page_size_var = tk.StringVar(value=f"{self.DEFAULT_PAGE_SIZE}条/页")
        _v_ps = ttk.Combobox(
            pager, state="readonly", width=9,
            values=[f"{n}条/页" for n in self.PAGE_SIZE_OPTIONS],
            textvariable=self.v_page_size_var)
        _v_ps.pack(side=tk.LEFT, padx=(0, 6))
        _v_ps.bind("<<ComboboxSelected>>", self._on_verify_page_size)
        self.v_page_info = ttk.Label(pager, text="共 0 条 · 每页 10 条 · 已勾选 0 条",
                                     style="Muted.TLabel")
        self.v_page_info.pack(side=tk.RIGHT, padx=(10, 2))
        pager_box = ttk.Frame(pager)
        pager_box.pack(side=tk.RIGHT)
        for text, cmd, w in (("首页", lambda: self._v_goto_page(1), 6),
                             ("上一页", lambda: self._v_goto_page(self.v_page - 1), 7)):
            ttk.Button(pager_box, text=text, command=cmd, width=w,
                       style="Ghost.TButton").pack(side=tk.LEFT, padx=(0, 4))
        self.v_page_no = ttk.Label(pager_box, text="第 1/1 页", style="Muted.TLabel")
        self.v_page_no.pack(side=tk.LEFT, padx=4)
        for text, cmd, w in (("下一页", lambda: self._v_goto_page(self.v_page + 1), 7),
                             ("末页", lambda: self._v_goto_page(10 ** 9), 6)):
            ttk.Button(pager_box, text=text, command=cmd, width=w,
                       style="Ghost.TButton").pack(side=tk.LEFT, padx=(4, 0))

        # ---------- 表格 ----------
        tree_wrap = ttk.Frame(f)
        tree_wrap.pack(fill=tk.BOTH, expand=True, padx=14, pady=(0, 2))
        self.v_tree = ttk.Treeview(tree_wrap, columns=self.V_COLS,
                                   show="tree headings", height=10, selectmode="none")
        # 勾选框图片：表头与行内共用同一套样式
        self.v_chk_img_off = _make_check_img(None)
        self.v_chk_img_on = _make_check_img(COLOR_CHECK_ON)

        def toggle_page_check():
            if len(self._v_checked_ids()) >= len(self.v_tree.get_children()) and \
                    len(self.v_tree.get_children()) > 0:
                self.check_verify_none()
            else:
                self.check_verify_all()

        self.v_tree.heading("#0", image=self.v_chk_img_off, text="",
                            command=toggle_page_check)
        self.v_tree.column("#0", width=44, minwidth=44, stretch=False, anchor=tk.CENTER)
        col_w = 150
        center_cols = {"核对结果", "回读结果", "核对时间", "审核状态"}
        for c in self.V_COLS:
            self.v_tree.heading(c, text=c, anchor=tk.CENTER)
            self.v_tree.column(c, width=col_w, minwidth=90, stretch=True,
                               anchor=(tk.CENTER if c in center_cols else tk.W))
        vsb = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.v_tree.yview)
        hsb = ttk.Scrollbar(tree_wrap, orient="horizontal", command=self.v_tree.xview)
        self.v_tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.v_tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        tree_wrap.rowconfigure(0, weight=1)
        tree_wrap.columnconfigure(0, weight=1)
        self.v_tree.tag_configure("even", background=COLOR_PANEL)
        self.v_tree.tag_configure("odd", background="#f7fafc")
        self.v_tree.tag_configure("marked", background=COLOR_ROW_MARK,
                                  foreground=COLOR_ROW_MARK_FG)
        self.v_tree.bind("<ButtonRelease-1>", self._on_verify_row_click)
        self.v_tree.bind("<Double-1>", self._on_verify_double_click)
        self._v_cell_tip = None
        self.v_tree.bind("<Motion>", self._show_verify_cell_tip)
        self.v_tree.bind("<Leave>", lambda e: self._schedule_hide_tip("_v_cell_tip"))
        # 勾选状态：iid(记录id) -> True
        self.v_checked = set()
        # 分页状态
        self.v_page = 1
        self.v_total = 0

    def refresh_verify_filters(self):
        # 执行选择：仅列出登录模块中已登录的雀手账号（多选）
        self.ve_qz.set_options(list(store.get_logged_in_qz_accounts().keys()))
        self._refresh_verify_shops()
        # 核对记录 · 店铺名称下拉：以实际产生的记录为准（记录表去重店铺）
        shop_values = ["全部"] + address_verify.distinct_shops()
        self.vf_shop["values"] = shop_values
        if self.vf_shop.get() not in shop_values:
            self.vf_shop.set("全部")

    def _refresh_verify_shops(self):
        # 核对店铺：所选雀手账号下、且千牛账号已登录的店铺（多选）
        qzs = self.ve_qz.get()
        data = store.load_store()
        qn_accounts = store.get_qn_accounts()
        shops = []
        for q in qzs:
            for name, item in (data.get("shops", {}).get(q, {}) or {}).items():
                qn = (item.get("qn_account") or "").strip()
                if qn and qn_accounts.get(qn, {}).get("login_ok") and name not in shops:
                    shops.append(name)
        self.ve_shop.set_options(shops)

    def _build_verify_pairs(self):
        qzs = self.ve_qz.get()
        shop_sel = set(self.ve_shop.get())
        data = store.load_store()
        qn_accounts = store.get_qn_accounts()
        pairs = []
        for q in qzs:
            for name, item in (data.get("shops", {}).get(q, {}) or {}).items():
                if shop_sel and name not in shop_sel:
                    continue
                qn = (item.get("qn_account") or "").strip()
                if qn and qn_accounts.get(qn, {}).get("login_ok"):
                    pairs.append((q, name))
        return pairs

    def start_verify(self):
        # 防重入：上一轮核对 worker 尚未退出时不允许重复启动（与 start_update 同范式）
        if getattr(self, "_verify_running", False):
            return
        reset_stop("verify")
        pairs = self._build_verify_pairs()
        if not pairs:
            messagebox.showinfo("提示", "没有可核对的店铺")
            return
        start = self.ve_start.get().strip()
        end = self.ve_end.get().strip()
        if not start or not end:
            messagebox.showinfo("提示", "请填写开始/结束日期（YYYY-MM-DD）")
            return
        try:
            interval = max(1, int(self.ve_interval.get().strip()))
        except Exception:
            interval = 60
        # 地址一致性判断仅支持大模型，统一使用「设置」中的大模型配置
        if not address_verify.llm_configured():
            self.ve_status.config(
                text="✗ 未配置大模型：请点击右上角「⚙ 设置」填写 base_url、api_key 与 model。",
                fg="#c00")
            if messagebox.askyesno(
                    "未配置大模型",
                    "地址一致性判断仅支持大模型，当前尚未配置。\n"
                    "请先在右上角「⚙ 设置」中填写 base_url、api_key 与 model。\n\n"
                    "是否现在打开设置？"):
                self.open_settings()
            return

        self.ve_status.config(text="正在核对…", fg="#666")
        self.ve_start_btn.config(state=tk.DISABLED)
        self.ve_stop_btn.config(state=tk.NORMAL)
        self._verify_running = True

        def work():
            set_scope("verify")
            ver_ev = stop_event("verify")
            err_title = err_msg = None
            stopped = False
            round_no = 0
            while not (ver_ev.is_set() or STOP_EVENT.is_set()):
                round_no += 1
                round_started = datetime.now()
                self.root.after(0, lambda: self.ve_status.config(
                    text="正在核对…", fg="#666"))
                log(f"\n[核对] [*] 开始地址核对（第 {round_no} 轮）："
                    f"{start} ~ {end}，共 {len(pairs)} 个店铺")
                round_ok = True
                try:
                    address_verify.run_verify(pairs, start, end)
                except address_verify.LLMNotConfiguredError as e:
                    # 未配置大模型属配置错误，无法自愈，终止任务
                    err_title, err_msg = "未配置大模型", str(e)
                    break
                except TaskStoppedException:
                    stopped = True
                    break
                except Exception as e:
                    # 单轮异常（大模型抖动、雀手风控、网络等）不结束任务：
                    # 记录后进入下一轮重试，避免「一次异常导致整晚停摆」。
                    round_ok = False
                    elapsed = (datetime.now() - round_started).total_seconds()
                    log(f"[核对] [!] 第 {round_no} 轮执行异常"
                        f"（耗时 {elapsed:.1f}s）：{e}")
                    import traceback
                    log(traceback.format_exc())
                    self.root.after(0, lambda n=round_no, iv=interval: self.ve_status.config(
                        text=f"⚠ 第 {n} 轮异常，{iv} 分钟后重试…", fg="#c00"))
                else:
                    elapsed = (datetime.now() - round_started).total_seconds()
                    log(f"[核对] [*] 第 {round_no} 轮核对完成，耗时 {elapsed:.1f}s")
                if ver_ev.is_set() or STOP_EVENT.is_set():
                    stopped = True
                    break
                if round_ok:
                    log(f"[核对] [*] 本轮核对结束，{interval} 分钟后再次执行...")
                    # 本轮完成：先把状态改为「本轮完成」，再等待下一轮
                    self.root.after(0, lambda iv=interval: self.ve_status.config(
                        text=f"✓ 本轮核对完成（{iv} 分钟后再次执行）", fg="#0a7a2f"))
                # 分钟级等待，期间每秒检查停止信号（异常轮同样等待后再重试）
                for _ in range(interval * 60):
                    if ver_ev.wait(1) or STOP_EVENT.is_set():
                        break
                if ver_ev.is_set() or STOP_EVENT.is_set():
                    stopped = True

            def done():
                self._verify_running = False
                self.ve_start_btn.config(state=tk.NORMAL)
                self.ve_stop_btn.config(state=tk.DISABLED)
                if err_title:
                    self._show_verify_error(err_title, err_msg)
                elif stopped:
                    self.ve_status.config(text="已停止", fg="#c00")
                    self.query_verify()
                    log("[核对] [*] 地址核对任务已停止")
                else:
                    self.ve_status.config(text="✓ 核对完成", fg="#0a7a2f")
                    self.query_verify()
                    log("[核对] [*] 地址核对任务已结束")
            self.root.after(0, done)
        threading.Thread(target=work, daemon=True).start()

    def _show_verify_error(self, title: str, msg: str):
        """在界面显著展示地址核对/大模型异常（状态栏 + 弹窗 + 日志）。"""
        self.ve_status.config(text=f"✗ {title}：{msg}", fg="#c00")
        log(f"[!] {title}: {msg}")
        messagebox.showerror(title, msg)

    def _verify_finished(self):
        self.ve_start_btn.config(state=tk.NORMAL)
        self.ve_stop_btn.config(state=tk.DISABLED)
        self.query_verify()
        log("[*] 地址核对任务已结束")

    def stop_verify(self):
        request_stop("verify")
        self.ve_stop_btn.config(state=tk.DISABLED)

    # ---- 核对记录：分页 / 勾选 / 审核 / 双击编辑 ----

    def reset_and_query_verify(self):
        """点「查询」回到第 1 页重新查询。"""
        self.v_page = 1
        self.query_verify()

    def _on_verify_page_size(self, _event=None):
        """切换每页条数：回到第 1 页重新查询。"""
        try:
            self.v_page_size = int(str(self.v_page_size_var.get())
                                   .replace("条/页", "").strip())
        except Exception:
            self.v_page_size = self.DEFAULT_PAGE_SIZE
        self.v_page = 1
        self.query_verify()

    def _v_goto_page(self, page: int):
        import math
        total_pages = max(1, math.ceil(self.v_total / self.v_page_size))
        self.v_page = max(1, min(page, total_pages))
        self.query_verify()

    def _v_filters(self) -> dict:
        review = dict(self.REVIEW_FILTER).get(self.vf_review.get(), "")
        result = self.vf_result.get()
        result = "" if result in ("", "全部") else result
        time_range = self.vf_time.get()
        time_range = "" if time_range in ("", "全部") else time_range
        shop = self.vf_shop.get()
        shop = "" if shop in ("", "全部") else shop
        memo = self.vf_memo.get().strip()
        memo = "" if memo in ("", address_verify.MEMO_FILTER_ALL) else memo
        readback = self.vf_readback.get().strip()
        readback = ("" if readback in ("", address_verify.READBACK_FILTER_ALL)
                    else readback)
        return dict(shop=shop, result=result,
                    review_status=review, time_range=time_range,
                    tid_keyword=self.vf_tid.get().strip(), memo=memo,
                    readback=readback)

    def query_verify(self):
        """按当前过滤条件查询当前页，按核对时间逆序。"""
        import math
        # 先同步「店铺名称」下拉（保留当前选择），确保核对中新店铺即时可见
        self._sync_shop_choice(self.vf_shop, address_verify.distinct_shops())
        flt = self._v_filters()
        self.v_total = address_verify.count_results(**flt)
        total_pages = max(1, math.ceil(self.v_total / self.v_page_size))
        self.v_page = max(1, min(self.v_page, total_pages))
        rows = address_verify.query_results(
            limit=self.v_page_size,
            offset=(self.v_page - 1) * self.v_page_size, **flt)

        for i in self.v_tree.get_children():
            self.v_tree.delete(i)
        # 只保留仍在本页的勾选
        page_ids = {str(r["id"]) for r in rows}
        self.v_checked &= page_ids
        for idx, r in enumerate(rows):
            iid = str(r["id"])
            tags = ["odd" if idx % 2 else "even"]
            review_text = address_verify.REVIEW_TEXT.get(
                r["review_status"], r["review_status"])
            if r["review_status"] == address_verify.REVIEW_PENDING:
                review_text = f"{review_text}  ▾"
            self.v_tree.insert(
                "", tk.END, iid=iid,
                image=(self.v_chk_img_on if iid in self.v_checked
                       else self.v_chk_img_off),
                values=(r["shop"], r["tid"], r["merchant_addr"],
                        r["upstream_addr"], r["result"], r["memo"],
                        (r.get("readback") or address_verify.READBACK_NONE),
                        r["ts"], review_text),
                tags=tuple(tags))
        checked_n = len(self._v_checked_ids())
        self.v_page_no.config(text=f"第 {self.v_page}/{total_pages} 页")
        self.v_page_info.config(
            text=f"共 {self.v_total} 条 · 每页 {self.v_page_size} 条 · "
                 f"已勾选 {checked_n} 条")
        self._sync_v_check_heading()
        log(f"[*] 查询地址核对结果：共 {self.v_total} 条，当前第 {self.v_page} 页")

    def _v_checked_ids(self) -> list[int]:
        return [int(i) for i in self.v_checked if self.v_tree.exists(i)]

    def check_verify_all(self):
        """全选当前页。"""
        for iid in self.v_tree.get_children():
            self.v_checked.add(iid)
            self.v_tree.item(iid, image=self.v_chk_img_on)
        self._update_v_checked_count()

    def check_verify_none(self):
        """清空全部勾选。"""
        self.v_checked.clear()
        for iid in self.v_tree.get_children():
            self.v_tree.item(iid, image=self.v_chk_img_off)
        self._update_v_checked_count()

    def _update_v_checked_count(self):
        self.v_page_info.config(
            text=self.v_page_info.cget("text").rsplit(" · 已勾选", 1)[0]
            + f" · 已勾选 {len(self._v_checked_ids())} 条")
        self._sync_v_check_heading()

    def _sync_v_check_heading(self):
        """表头方框跟随勾选状态：整页已勾选显示浅蓝填充。"""
        children = self.v_tree.get_children()
        all_checked = bool(children) and len(self._v_checked_ids()) >= len(children)
        self.v_tree.heading("#0", image=(self.v_chk_img_on if all_checked
                                         else self.v_chk_img_off), text="")

    def _popup_verify_review_menu(self, iid: str, x_root: int, y_root: int):
        """点击审核状态单元格：弹出菜单选择审核通过/驳回（单条）。"""
        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(
            label="✔  审核通过",
            command=lambda: self._review_verify_one(
                iid, address_verify.REVIEW_APPROVED))
        menu.add_command(
            label="✘  审核驳回",
            command=lambda: self._review_verify_one(
                iid, address_verify.REVIEW_REJECTED))
        try:
            menu.tk_popup(x_root, y_root)
        finally:
            menu.grab_release()

    def _review_verify_one(self, iid: str, status: str):
        n = address_verify.batch_review([int(iid)], status, note="")
        label = "通过" if status == address_verify.REVIEW_APPROVED else "驳回"
        log(f"[+] 核对记录 {iid} 审核{label}，影响 {n} 条")
        self.query_verify()

    # ---------- 通用单元格悬停提示（仅前 N 列，可选中复制） ----------
    _TIP_HIDE_DELAY_MS = 260

    def _show_verify_cell_tip(self, event):
        """鼠标悬停在核对记录前 4 列时，弹出完整内容提示。"""
        self._show_cell_tip(self.v_tree, "_v_cell_tip", event, max_col=4)

    def _hide_verify_cell_tip(self):
        self._destroy_tip("_v_cell_tip")

    def _show_cell_tip(self, tree, attr: str, event, max_col: int):
        """显示单元格完整内容提示。

        仅对前 max_col 列（1 起算，勾选列 #0 不计）生效；无论内容是否被
        列宽截断都显示完整内容。提示框可选中文本，移动鼠标进入提示框时
        不消失，便于复制。
        """
        iid = tree.identify_row(event.y)
        col = tree.identify_column(event.x)
        region = tree.identify("region", event.x, event.y)
        if (not iid or not col or col == "#0" or region != "cell"
                or not col[1:].isdigit() or int(col[1:]) > max_col):
            self._schedule_hide_tip(attr)
            return
        try:
            text = tree.set(iid, col)
        except tk.TclError:
            self._schedule_hide_tip(attr)
            return
        text = "" if text is None else str(text)
        if not text.strip():
            self._schedule_hide_tip(attr)
            return
        key = (iid, col, text)
        tip = getattr(self, attr, None)
        if (tip is not None and tip.winfo_exists()
                and getattr(self, attr + "_key", None) == key):
            self._cancel_hide_tip(attr)          # 同一单元格，保持显示
            return
        self._destroy_tip(attr)

        # 估算显示宽度（中文按 2 字符）与行数
        width = min(max(24, sum(2 if ord(ch) > 127 else 1 for ch in text) + 2), 68)
        est_lines = 0
        for line in text.split("\n"):
            w = sum(2 if ord(c) > 127 else 1 for c in line)
            est_lines += max(1, -(-w // max(1, width)))
        height = min(max(1, est_lines), 14)

        top = tk.Toplevel(self.root)
        top.configure(background="#ffffff")
        top.wm_overrideredirect(True)
        try:
            top.wm_attributes("-topmost", True)
        except tk.TclError:
            pass
        frame = tk.Frame(top, background="#ffffff", relief=tk.SOLID, borderwidth=1)
        frame.pack(fill=tk.BOTH, expand=True)
        txt = tk.Text(frame, wrap=tk.CHAR, width=width, height=height,
                      background="#ffffff", foreground="#111111",
                      relief=tk.FLAT, borderwidth=0,
                      font=("Helvetica", 10), padx=4, pady=2, cursor="xterm",
                      takefocus=True)
        txt.insert("1.0", text)

        def _on_tip_key(e):
            # 放行带修饰键的操作（Cmd/Ctrl+C 复制、Cmd/Ctrl+A 全选），其余拦截（只读）
            if e.state & (0x4 | 0x8):
                return
            return "break"

        def _copy_sel(_e=None):
            try:
                sel = txt.get("sel.first", "sel.last")
            except tk.TclError:
                return
            self.root.clipboard_clear()
            self.root.clipboard_append(sel)

        txt.bind("<Key>", _on_tip_key)
        txt.bind("<<Copy>>", _copy_sel)
        txt.bind("<ButtonRelease-1>", lambda e: txt.focus_force())
        txt.bind("<Enter>", lambda e: self._cancel_hide_tip(attr))
        txt.bind("<Leave>", lambda e: self._schedule_hide_tip(attr))
        # 右键菜单：复制选中 / 全选，避免 overrideredirect 窗口取不到快捷键焦点
        menu = tk.Menu(txt, tearoff=0)
        menu.add_command(label="复制", command=_copy_sel)
        menu.add_command(
            label="全选",
            command=lambda: (txt.tag_add("sel", "1.0", "end-1c"),
                             txt.focus_force()))

        def _popup_menu(e):
            self._cancel_hide_tip(attr)
            try:
                txt.focus_force()
            except tk.TclError:
                pass
            try:
                menu.tk_popup(e.x_root, e.y_root)
            finally:
                menu.grab_release()

        txt.bind("<Button-3>", _popup_menu)
        txt.pack(fill=tk.BOTH, expand=True)
        setattr(self, attr + "_menu", menu)

        x = event.x_root + 14
        y = event.y_root + 16
        top.update_idletasks()
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        tw = top.winfo_reqwidth()
        th = top.winfo_reqheight()
        if x + tw > sw - 8:
            x = max(8, sw - tw - 8)
        if y + th > sh - 8:
            y = max(8, event.y_root - th - 10)
        top.wm_geometry(f"+{x}+{y}")

        setattr(self, attr, top)
        setattr(self, attr + "_key", key)

    def _destroy_tip(self, attr: str):
        self._cancel_hide_tip(attr)
        menu = getattr(self, attr + "_menu", None)
        if menu is not None:
            try:
                menu.destroy()
            except tk.TclError:
                pass
        setattr(self, attr + "_menu", None)
        tip = getattr(self, attr, None)
        if tip is not None:
            try:
                if tip.winfo_exists():
                    tip.destroy()
            except tk.TclError:
                pass
        setattr(self, attr, None)
        setattr(self, attr + "_key", None)

    def _schedule_hide_tip(self, attr: str):
        self._cancel_hide_tip(attr)
        job = self.root.after(self._TIP_HIDE_DELAY_MS,
                              lambda: self._maybe_hide_tip(attr))
        setattr(self, attr + "_hide_job", job)

    def _cancel_hide_tip(self, attr: str):
        job = getattr(self, attr + "_hide_job", None)
        if job is not None:
            try:
                self.root.after_cancel(job)
            except Exception:
                pass
            setattr(self, attr + "_hide_job", None)

    def _maybe_hide_tip(self, attr: str):
        tip = getattr(self, attr, None)
        if tip is None or not tip.winfo_exists():
            setattr(self, attr, None)
            return
        try:
            px, py = self.root.winfo_pointerxy()
        except tk.TclError:
            self._destroy_tip(attr)
            return
        # 鼠标仍停留在提示框或正打开的右键菜单上则保留
        for obj in (tip, getattr(self, attr + "_menu", None)):
            if obj is None:
                continue
            try:
                if not obj.winfo_ismapped():
                    continue
                ox, oy = obj.winfo_rootx(), obj.winfo_rooty()
                ow, oh = obj.winfo_width(), obj.winfo_height()
            except tk.TclError:
                continue
            if ox <= px <= ox + ow and oy <= py <= oy + oh:
                return
        self._destroy_tip(attr)

    def _mark_tree_row(self, tree, iid: str):
        """单击记录行：当前点击行整行变红；再次点击同一行取消红色。

        仅改变整行背景，不影响行首勾选框图片与勾选状态。
        """
        if not iid or not tree.exists(iid):
            return
        tags = tree.item(iid, "tags") or ()
        if isinstance(tags, str):
            tags = (tags,)
        if "marked" in tags:
            # 再次点击同一行：取消该行红色，恢复奇偶底色
            for idx, child in enumerate(tree.get_children()):
                if child == iid:
                    tree.item(child, tags=("odd" if idx % 2 else "even",))
                    break
            return
        for idx, child in enumerate(tree.get_children()):
            if child == iid:
                tree.item(child, tags=("marked",))
            else:
                tree.item(child, tags=("odd" if idx % 2 else "even",))

    def _on_verify_row_click(self, event):
        iid = self.v_tree.identify_row(event.y)
        if not iid:
            return
        self._mark_tree_row(self.v_tree, iid)
        col = self.v_tree.identify_column(event.x)
        # 勾选列用 tree 列（#0）承载，整列都是图片，region 为 "tree"
        if col == "#0":
            if iid in self.v_checked:
                self.v_checked.discard(iid)
                self.v_tree.item(iid, image=self.v_chk_img_off)
            else:
                self.v_checked.add(iid)
                self.v_tree.item(iid, image=self.v_chk_img_on)
            self._update_v_checked_count()
            return
        if self.v_tree.identify("region", event.x, event.y) != "cell":
            return
        # 点「审核状态」列：弹出审核菜单
        cols = self.v_tree["columns"]
        idx = int(col[1:]) - 1
        if 0 <= idx < len(cols) and cols[idx] == "审核状态":
            self._hide_verify_cell_tip()
            self._popup_verify_review_menu(iid, event.x_root, event.y_root)

    def _on_verify_double_click(self, event):
        """双击记录行：编辑核对结果与备注内容，并同步备注到订单。"""
        if self._copy_order_cell_if_dblclick(self.v_tree, event, "订单号"):
            return
        # 双击「寄回地址 / 退货地址」列：复制该单元格文本（空值不复制）
        if self._copy_cell_if_dblclick(
                self.v_tree, event, ("寄回地址", "退货地址")):
            return
        iid = self.v_tree.identify_row(event.y)
        if not iid:
            return
        col = self.v_tree.identify_column(event.x)
        if col == "#0":                     # 勾选列不触发编辑
            return
        cols = self.v_tree["columns"]
        idx = int(col[1:]) - 1
        if 0 <= idx < len(cols) and cols[idx] == "审核状态":
            return
        rec = address_verify.get_result(int(iid))
        if not rec:
            return
        self._open_verify_edit_dialog(rec)

    def _open_verify_edit_dialog(self, rec: dict):
        """双击编辑弹窗：修改核对结果与备注内容，确定后同步备注接口。"""
        top = tk.Toplevel(self.root)
        top.title("修改核对结果与备注")
        top.transient(self.root)
        top.grab_set()
        top.resizable(False, False)

        body = ttk.Frame(top, padding=(18, 14))
        body.pack(fill=tk.BOTH, expand=True)

        ttk.Label(body, text=f"订单号：{rec['tid']}").grid(
            row=0, column=0, columnspan=2, sticky=tk.W, pady=(0, 10))
        ttk.Label(body, text="核对结果").grid(row=1, column=0, sticky=tk.E,
                                       padx=(0, 8), pady=4)
        result_var = tk.StringVar(value=rec["result"] or "一致")
        ttk.Combobox(body, state="readonly", width=24,
                     values=["一致", "不一致"],
                     textvariable=result_var).grid(
            row=1, column=1, sticky=tk.EW, pady=4)

        ttk.Label(body, text="备注内容").grid(row=2, column=0, sticky=tk.NE,
                                       padx=(0, 8), pady=4)
        memo_entry = tk.Text(
            body, width=40, height=4, wrap=tk.WORD,
            bg="#ffffff", fg="#111111", insertbackground="#111111",
            selectbackground="#bcd7f5", selectforeground="#111111",
            relief=tk.SOLID, borderwidth=1)
        memo_entry.grid(row=2, column=1, sticky=tk.EW, pady=4)
        memo_entry.insert("1.0", rec.get("memo") or "")
        memo_entry.focus_set()

        def on_ok():
            new_result = result_var.get().strip()
            new_memo = memo_entry.get("1.0", tk.END).strip()
            # 备注内容原样使用编辑框输入；未输入时即为空字符串 ""
            sync_memo = new_memo
            top.destroy()
            rec_id = rec["id"]
            refund_id = rec.get("refund_id") or ""
            qz = rec.get("qz") or ""
            shop = rec.get("shop") or ""
            tid = rec.get("tid") or ""
            self.ve_status.config(
                text=f"正在同步订单 {tid} 备注并回读校验…", fg="#666")

            # 先推送并回读确认，再把备注与「回读结果」一并落库
            def work():
                ok, rb_status, rb_value = address_verify.push_memo_detail(
                    qz, refund_id, sync_memo, shop=shop, tid=tid)
                memo_saved = sync_memo if ok else ""
                address_verify.update_result_and_memo(
                    rec_id, new_result, memo_saved, noted=ok,
                    readback=rb_status, readback_value=rb_value)
                if ok:
                    log(f"[+] 核对记录 {rec_id} 已修改：结果={new_result}，"
                        f"备注={memo_saved!r}，回读结果={rb_status}")
                    log(f"[+] 订单 {tid} 备注已同步：{memo_saved!r}")
                else:
                    log(f"[!] 核对记录 {rec_id} 已修改：结果={new_result}，备注=空串，"
                        f"回读结果={rb_status}"
                        f"（重试 {address_verify.MEMO_MAX_RETRY} 次仍未确认，"
                        f"refund_id={refund_id}）")
                self.root.after(0, self.query_verify)

            threading.Thread(target=work, daemon=True).start()

        def on_cancel():
            top.destroy()

        btn_row = ttk.Frame(body)
        btn_row.grid(row=3, column=0, columnspan=2, sticky=tk.E, pady=(12, 0))
        ttk.Button(btn_row, text="取消", command=on_cancel,
                   style="Ghost.TButton").pack(side=tk.RIGHT)
        ttk.Button(btn_row, text="确定并同步备注", command=on_ok,
                   style="Accent.TButton").pack(side=tk.RIGHT, padx=(0, 8))
        body.columnconfigure(1, weight=1)
        top.wait_window()

    def verify_batch_approve(self):
        ids = self._v_checked_ids()
        if not ids:
            messagebox.showinfo("提示", "请先勾选要审核的记录（点表格勾选列，或点击表头方框全选）")
            return
        if not messagebox.askyesno(
                "批量审核通过",
                f"确认将勾选的 {len(ids)} 条核对记录审核为「已通过」？"):
            return
        address_verify.batch_review(ids, address_verify.REVIEW_APPROVED)
        log(f"[+] 批量审核通过 {len(ids)} 条核对记录")
        self.query_verify()

    def verify_batch_reject(self):
        ids = self._v_checked_ids()
        if not ids:
            messagebox.showinfo("提示", "请先勾选要审核的记录（点表格勾选列）")
            return
        note = simpledialog.askstring(
            "批量审核驳回",
            f"将勾选的 {len(ids)} 条核对记录审核为「已驳回」。\n审核意见（允许为空）：",
            parent=self.root)
        if note is None:
            return
        n = address_verify.batch_review(ids, address_verify.REVIEW_REJECTED,
                                        note=(note or "").strip())
        log(f"[+] 批量审核驳回 {n} 条核对记录")
        self.query_verify()

    # ==================== 地址更新记录（地址更新页签内） ====================
    REVIEW_FILTER = [("全部", ""), ("待审核", "pending"), ("已通过", "approved"),
                     ("已驳回", "rejected")]
    # 分页：每页条数可选（默认 10 条/页）
    PAGE_SIZE_OPTIONS = (10, 20, 50, 100)
    DEFAULT_PAGE_SIZE = 10

    def _build_records_panel(self):
        f = self.tab_update

        filt = ttk.LabelFrame(f, text="更新记录 · 查询过滤", padding=(14, 10))
        filt.pack(fill=tk.X, padx=14, pady=(2, 6))

        # 三组条件等宽网格：标签统一宽度右对齐，输入控件等比拉伸，两行严格对齐
        for col in (1, 3, 5):
            filt.columnconfigure(col, weight=1, uniform="urcol")

        def _lab(text, row, col):
            ttk.Label(filt, text=text, width=8, anchor=tk.E).grid(
                row=row, column=col, padx=(4, 8), pady=4, sticky=tk.E)

        # 第一行：店铺名称 / 订单号 / 结果
        _lab("店铺名称", 0, 0)
        self.ur_shop = ttk.Combobox(filt, state="readonly")
        self.ur_shop.grid(row=0, column=1, padx=(0, 24), pady=4, sticky=tk.EW)
        _lab("订单号", 0, 2)
        self.ur_tid = ttk.Entry(filt)
        self.ur_tid.grid(row=0, column=3, padx=(0, 24), pady=4, sticky=tk.EW)
        _lab("结果", 0, 4)
        self.ur_result = ttk.Combobox(filt, state="readonly",
                                      values=["全部", "成功", "失败"])
        self.ur_result.set("全部")
        self.ur_result.grid(row=0, column=5, pady=4, sticky=tk.EW)

        # 第二行：审核状态 / 操作时间
        _lab("审核状态", 1, 0)
        self.ur_review = ttk.Combobox(filt, state="readonly",
                                      values=[t for t, _ in self.REVIEW_FILTER])
        self.ur_review.set("待审核")
        self.ur_review.grid(row=1, column=1, padx=(0, 24), pady=4, sticky=tk.EW)
        _lab("操作时间", 1, 2)
        self.ur_time = ttk.Combobox(filt, state="readonly",
                                    values=["全部", "今日", "昨日", "7天", "30天", "90天"])
        self.ur_time.set("全部")
        self.ur_time.grid(row=1, column=3, padx=(0, 24), pady=4, sticky=tk.EW)

        # 第二行右侧：失败原因（多选，可选项来自库中实际失败原因去重；空选=全部）
        _lab("失败原因", 1, 4)
        self.ur_fail = MultiSelect(filt, width=18, placeholder="全部（多选）",
                                   on_change=self._on_fail_reason_change)
        self.ur_fail.widget().grid(row=1, column=5, pady=4, sticky=tk.EW)

        # 第三行：左侧批量审核按钮，右侧查询按钮
        btn_row = ttk.Frame(filt)
        btn_row.grid(row=2, column=0, columnspan=6, pady=(8, 0), sticky=tk.EW)
        ttk.Button(btn_row, text="批量通过", command=self.batch_approve,
                   style="Accent.TButton").pack(side=tk.LEFT)
        ttk.Button(btn_row, text="批量驳回", command=self.batch_reject,
                   style="Danger.TButton").pack(side=tk.LEFT, padx=(10, 0))
        ttk.Button(btn_row, text="查 询", command=self.reset_and_query,
                   style="Query.TButton").pack(side=tk.RIGHT)
        ttk.Button(btn_row, text="导出 Excel", command=self.export_update_records,
                   style="Ghost.TButton").pack(side=tk.RIGHT, padx=(0, 8))

        # 表格：勾选(tree列) / 店铺名称 / 订单号 / 千牛地址 / 雀手地址 /
        # 更新结果 / 失败原因 / 操作时间 / 审核状态
        cols = ("店铺名称", "订单号", "千牛地址", "雀手地址", "更新结果",
                "失败原因", "操作时间", "审核状态")

        # 分页条：先于表格 pack 到底部，保证任何窗口高度下都不会被裁切；
        # 全部内容靠右下角展示。
        pager = ttk.Frame(f)
        pager.pack(side=tk.BOTTOM, fill=tk.X, padx=14, pady=(2, 10))
        # 每页条数下拉（默认 10 条/页）
        self.ur_page_size = self.DEFAULT_PAGE_SIZE
        self.ur_page_size_var = tk.StringVar(value=f"{self.DEFAULT_PAGE_SIZE}条/页")
        _ur_ps = ttk.Combobox(
            pager, state="readonly", width=9,
            values=[f"{n}条/页" for n in self.PAGE_SIZE_OPTIONS],
            textvariable=self.ur_page_size_var)
        _ur_ps.pack(side=tk.LEFT, padx=(0, 6))
        _ur_ps.bind("<<ComboboxSelected>>", self._on_record_page_size)
        self.ur_page_info = ttk.Label(pager, text="共 0 条 · 每页 10 条 · 已勾选 0 条",
                                      style="Muted.TLabel")
        self.ur_page_info.pack(side=tk.RIGHT, padx=(10, 2))
        pager_box = ttk.Frame(pager)
        pager_box.pack(side=tk.RIGHT)
        for text, cmd, w in (("首页", lambda: self._goto_page(1), 6),
                             ("上一页", lambda: self._goto_page(self.ur_page - 1), 7)):
            ttk.Button(pager_box, text=text, command=cmd, width=w,
                       style="Ghost.TButton").pack(side=tk.LEFT, padx=(0, 4))
        self.ur_page_no = ttk.Label(pager_box, text="第 1/1 页", style="Muted.TLabel")
        self.ur_page_no.pack(side=tk.LEFT, padx=4)
        for text, cmd, w in (("下一页", lambda: self._goto_page(self.ur_page + 1), 7),
                             ("末页", lambda: self._goto_page(10 ** 9), 6)):
            ttk.Button(pager_box, text=text, command=cmd, width=w,
                       style="Ghost.TButton").pack(side=tk.LEFT, padx=(4, 0))

        tree_wrap = ttk.Frame(f)
        tree_wrap.pack(fill=tk.BOTH, expand=True, padx=14, pady=(0, 2))
        # 用 tree 列（#0）承载勾选框图片，使行内勾选框与表头方框完全一致
        self.ur_tree = ttk.Treeview(tree_wrap, columns=cols,
                                    show="tree headings",
                                    height=6, selectmode="none")

        # 方形复选框图片：表头与行内共用同一套样式
        self._chk_img_off = _make_check_img(None)           # 空心方框
        self._chk_img_on = _make_check_img(COLOR_CHECK_ON)  # 加深填充

        def toggle_page_check():
            if len(self._checked_ids()) >= len(self.ur_tree.get_children()) and \
                    len(self.ur_tree.get_children()) > 0:
                self.check_page_none()
            else:
                self.check_page_all()

        self.ur_tree.heading("#0", image=self._chk_img_off, text="",
                             command=toggle_page_check)
        self.ur_tree.column("#0", width=44, minwidth=44, stretch=False,
                            anchor=tk.CENTER)

        # 其余列等宽、均匀拉伸
        col_w = 150
        center_cols = {"更新结果", "操作时间", "审核状态"}
        for c in cols:
            self.ur_tree.heading(c, text=c, anchor=tk.CENTER)
            self.ur_tree.column(c, width=col_w, minwidth=90, stretch=True,
                                anchor=(tk.CENTER if c in center_cols else tk.W))
        vsb = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.ur_tree.yview)
        hsb = ttk.Scrollbar(tree_wrap, orient="horizontal", command=self.ur_tree.xview)
        self.ur_tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.ur_tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        tree_wrap.rowconfigure(0, weight=1)
        tree_wrap.columnconfigure(0, weight=1)
        self.ur_tree.tag_configure("even", background=COLOR_PANEL)
        self.ur_tree.tag_configure("odd", background="#f7fafc")
        self.ur_tree.tag_configure("marked", background=COLOR_ROW_MARK,
                                   foreground=COLOR_ROW_MARK_FG)
        # 点「选」列切换勾选；双击行打开人工重做弹窗
        self.ur_tree.bind("<ButtonRelease-1>", self._on_record_row_click)
        self.ur_tree.bind("<Double-1>", self._on_record_double_click)
        # 悬停单元格显示完整内容（超长被截断时）
        self._cell_tip = None
        self.ur_tree.bind("<Motion>", self._show_record_cell_tip)
        self.ur_tree.bind("<Leave>", lambda e: self._schedule_hide_tip("_cell_tip"))
        # 勾选状态：iid(记录id) -> True
        self.ur_checked = set()
        # 分页状态
        self.ur_page = 1
        self.ur_total = 0

    def refresh_record_filters(self):
        """店铺名称下拉：以实际产生的记录为准（记录表去重店铺）。"""
        shop_values = ["全部"] + update_records.distinct_shops()
        self.ur_shop["values"] = shop_values
        if self.ur_shop.get() not in shop_values:
            self.ur_shop.set("全部")
        self._refresh_fail_reason_options()

    def _sync_shop_choice(self, combo, shops):
        """同步「店铺名称」下拉当前可选值，尽量保留已选中的店铺。

        用于查询/翻页/运行后刷新等场景：若期间新产生记录（出现新店铺），
        下拉能立即反映最新店铺集合；当前已选值仍有效则保持不变，
        失效（店铺已无记录）才回退到「全部」。异常静默，避免影响主流程。
        """
        try:
            current = combo.get()
            values = ["全部"] + [s for s in (shops or []) if s]
            combo["values"] = values
            if current not in values:
                combo.set("全部")
        except Exception:
            pass

    @staticmethod
    def _record_time_range(text: str) -> tuple[str, str]:
        now = datetime.now()
        if text == "今日":
            return now.strftime("%Y-%m-%d"), now.strftime("%Y-%m-%d")
        if text == "昨日":
            y = now - timedelta(days=1)
            return y.strftime("%Y-%m-%d"), y.strftime("%Y-%m-%d")
        if text == "7天":
            return (now - timedelta(days=6)).strftime("%Y-%m-%d"), now.strftime("%Y-%m-%d")
        if text == "30天":
            return (now - timedelta(days=29)).strftime("%Y-%m-%d"), now.strftime("%Y-%m-%d")
        if text == "90天":
            return (now - timedelta(days=89)).strftime("%Y-%m-%d"), now.strftime("%Y-%m-%d")
        return "", ""

    def reset_and_query(self):
        """点「查询」回到第 1 页重新查询。"""
        self.ur_page = 1
        self.query_update_records()

    def _on_record_page_size(self, _event=None):
        """切换每页条数：回到第 1 页重新查询。"""
        try:
            self.ur_page_size = int(str(self.ur_page_size_var.get())
                                    .replace("条/页", "").strip())
        except Exception:
            self.ur_page_size = self.DEFAULT_PAGE_SIZE
        self.ur_page = 1
        self.query_update_records()

    def _goto_page(self, page: int):
        import math
        total_pages = max(1, math.ceil(self.ur_total / self.ur_page_size))
        self.ur_page = max(1, min(page, total_pages))
        self.query_update_records()

    def _record_filters(self) -> dict:
        review = dict(self.REVIEW_FILTER).get(self.ur_review.get(), "")
        result = {"成功": "success", "失败": "fail"}.get(self.ur_result.get(), "")
        time_start, time_end = self._record_time_range(self.ur_time.get())
        shop = self.ur_shop.get()
        shop = "" if shop in ("", "全部") else shop
        fail_reasons = self.ur_fail.get() if getattr(self, "ur_fail", None) else []
        return dict(review_status=review, result=result,
                    time_start=time_start, time_end=time_end,
                    shop=shop,
                    tid_keyword=self.ur_tid.get().strip(),
                    fail_reasons=fail_reasons)

    def _on_fail_reason_change(self):
        """失败原因多选变化：回到第 1 页并按新条件重新查询。"""
        self.ur_page = 1
        self.query_update_records()

    def _refresh_fail_reason_options(self):
        """同步「失败原因」下拉可选值（保留已选项），空值/空白自动排除。

        仅当可选集合发生变化时才重建菜单，避免每次条件变化都重建下拉菜单
        （多选时反复重建会导致正在展开的菜单被关闭）。
        """
        ms = getattr(self, "ur_fail", None)
        if ms is None:
            return
        try:
            opts = update_records.distinct_fail_reasons()
        except Exception:
            return
        if opts == list(getattr(ms, "options", [])):
            return
        ms.set_options(opts, keep=True)

    def query_update_records(self):
        """按当前过滤条件查询当前页，按操作时间逆序。"""
        import math
        # 先同步「店铺名称」下拉（保留当前选择），确保运行中新增记录/新店铺即时可见
        self._sync_shop_choice(self.ur_shop, update_records.distinct_shops())
        self._refresh_fail_reason_options()
        flt = self._record_filters()
        self.ur_total = update_records.count_records(**flt)
        total_pages = max(1, math.ceil(self.ur_total / self.ur_page_size))
        self.ur_page = max(1, min(self.ur_page, total_pages))
        rows = update_records.query_records(
            limit=self.ur_page_size,
            offset=(self.ur_page - 1) * self.ur_page_size, **flt)

        for i in self.ur_tree.get_children():
            self.ur_tree.delete(i)
        # 只保留仍在本页的勾选
        page_ids = {str(r["id"]) for r in rows}
        self.ur_checked &= page_ids
        for idx, r in enumerate(rows):
            iid = str(r["id"])
            tags = ["odd" if idx % 2 else "even"]
            review_text = update_records.REVIEW_TEXT.get(
                r["review_status"], r["review_status"])
            if r["review_status"] == "pending":
                review_text = f"{review_text}  ▾"
            self.ur_tree.insert("", tk.END, iid=iid,
                                image=(self._chk_img_on if iid in self.ur_checked
                                       else self._chk_img_off),
                                values=(r["shop_name"],
                                        r["order_tid"],
                                        r["old_address"], r["new_address"],
                                        "成功" if r["result"] == "success" else "失败",
                                        r["fail_reason"],
                                        r["op_time"],
                                        review_text),
                                tags=tuple(tags))
        checked_n = len(self._checked_ids())
        self.ur_total_pages = total_pages
        self.ur_page_no.config(text=f"第 {self.ur_page}/{total_pages} 页")
        self.ur_page_info.config(
            text=f"共 {self.ur_total} 条 · 每页 {self.ur_page_size} 条 · "
                 f"已勾选 {checked_n} 条")
        self._sync_check_heading()

    def check_page_all(self):
        """全选当前页。"""
        for iid in self.ur_tree.get_children():
            self.ur_checked.add(iid)
            self.ur_tree.item(iid, image=self._chk_img_on)
        self._update_checked_count()

    def check_page_none(self):
        """清空全部勾选。"""
        self.ur_checked.clear()
        for iid in self.ur_tree.get_children():
            self.ur_tree.item(iid, image=self._chk_img_off)
        self._update_checked_count()

    def _update_checked_count(self):
        self.ur_page_info.config(text=self.ur_page_info.cget("text").rsplit(" · 已勾选", 1)[0]
                                 + f" · 已勾选 {len(self._checked_ids())} 条")
        self._sync_check_heading()

    def _sync_check_heading(self):
        """表头方框跟随勾选状态：整页已勾选显示浅蓝填充。"""
        children = self.ur_tree.get_children()
        all_checked = bool(children) and len(self._checked_ids()) >= len(children)
        self.ur_tree.heading("#0", image=(self._chk_img_on if all_checked
                                          else self._chk_img_off), text="")

    def _popup_review_menu(self, iid: str, x_root: int, y_root: int):
        """点击审核状态单元格：弹出菜单选择审核通过/驳回（单条）。"""
        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(label="✔  审核通过",
                         command=lambda: self._review_one(iid, update_records.REVIEW_APPROVED))
        menu.add_command(label="✘  审核驳回",
                         command=lambda: self._review_one(iid, update_records.REVIEW_REJECTED))
        try:
            menu.tk_popup(x_root, y_root)
        finally:
            menu.grab_release()

    def _review_one(self, iid: str, status: str):
        """单条审核（审核意见允许为空）。"""
        n = update_records.batch_review([int(iid)], status, note="")
        label = "通过" if status == update_records.REVIEW_APPROVED else "驳回"
        log(f"[+] 订单记录 {iid} 审核{label}，影响 {n} 条")
        self.query_update_records()

    def _show_record_cell_tip(self, event):
        """鼠标悬停在更新记录前 4 列（店铺/订单号/千牛地址/雀手地址）时弹出完整内容提示。"""
        self._show_cell_tip(self.ur_tree, "_cell_tip", event, max_col=4)

    def _hide_record_cell_tip(self):
        self._destroy_tip("_cell_tip")

    def _on_record_row_click(self, event):
        iid = self.ur_tree.identify_row(event.y)
        if not iid:
            return
        self._mark_tree_row(self.ur_tree, iid)
        col = self.ur_tree.identify_column(event.x)
        # 勾选列用 tree 列（#0）承载，整列都是图片，region 为 "tree"
        if col == "#0":
            if iid in self.ur_checked:
                self.ur_checked.discard(iid)
                self.ur_tree.item(iid, image=self._chk_img_off)
            else:
                self.ur_checked.add(iid)
                self.ur_tree.item(iid, image=self._chk_img_on)
            self._update_checked_count()
            return
        if self.ur_tree.identify("region", event.x, event.y) != "cell":
            return
        # 点「审核状态」列：弹出审核菜单（类似按钮，可选审核通过/驳回）
        cols = self.ur_tree["columns"]
        idx = int(col[1:]) - 1
        if 0 <= idx < len(cols) and cols[idx] == "审核状态":
            self._hide_record_cell_tip()
            self._popup_review_menu(iid, event.x_root, event.y_root)

    def _on_record_double_click(self, event):
        """双击记录行：打开人工重做弹窗（输入新地址，单独更新该订单）。"""
        if self._copy_order_cell_if_dblclick(self.ur_tree, event, "订单号"):
            return
        # 双击「千牛地址 / 雀手地址」列：复制该单元格文本（空值不复制）
        if self._copy_cell_if_dblclick(
                self.ur_tree, event, ("千牛地址", "雀手地址")):
            return
        iid = self.ur_tree.identify_row(event.y)
        if not iid:
            return
        # 双击「审核状态」列不触发重做（该列单击已弹出审核菜单）
        col = self.ur_tree.identify_column(event.x)
        if col == "#0":                     # 勾选列（tree 列）不触发重做
            return
        cols = self.ur_tree["columns"]
        idx = int(col[1:]) - 1
        if 0 <= idx < len(cols) and cols[idx] == "审核状态":
            return
        rec = update_records.get_record(int(iid))
        if not rec:
            return
        # 多子订单暂不支持修改：双击只提示，不打开重做弹窗
        if rec.get("fail_reason") == "订单子订单数量异常":
            messagebox.showinfo("提示", "该订单存在多子订单，不支持修改")
            return
        dlg = RedoDialog(self.root, rec)
        self.root.wait_window(dlg.top)
        if not dlg.confirmed:
            return
        new_address = dlg.new_address.strip()
        if not new_address:
            messagebox.showwarning("提示", "新地址不能为空")
            return
        # 生产环境：更新地址有次数限制，必须再次显式确认
        if not messagebox.askyesno(
                "确认重做（生产环境操作）",
                f"即将对订单 {rec['order_tid']} 执行地址更新：\n\n{new_address}\n\n"
                f"该操作作用于生产环境且同订单更新次数有限，确认执行？"):
            return

        def work():
            try:
                ok, reason = address_update.redo_order(rec, new_address)
            except Exception as e:
                import traceback
                log(traceback.format_exc())
                ok, reason = False, f"重做异常:{e}"
            update_records.apply_redo(int(rec["id"]), new_address, ok, reason)
            if ok:
                log(f"[+] 订单 {rec['order_tid']} 人工重做成功，记录已更新（待审核）")
            else:
                log(f"[!] 订单 {rec['order_tid']} 人工重做失败：{reason}")
            self.root.after(0, self.query_update_records)
        threading.Thread(target=work, daemon=True).start()

    # ---------- 导出 Excel（按当前过滤条件导出全部匹配记录，不受分页限制） ----------
    def _ask_export_path(self, default_name: str):
        return filedialog.asksaveasfilename(
            parent=self.root, title="导出 Excel",
            initialdir=config.APP_DIR, initialfile=default_name,
            defaultextension=".xlsx",
            filetypes=[("Excel 工作簿", "*.xlsx")])

    def export_update_records(self):
        """地址更新记录：按当前查询条件导出全部匹配记录为 .xlsx。"""
        try:
            self._refresh_fail_reason_options()
            flt = self._record_filters()
            total = update_records.count_records(**flt)
            rows = (update_records.query_records(limit=total, offset=0, **flt)
                    if total else [])
            headers = ("店铺名称", "订单号", "千牛地址", "雀手地址",
                       "更新结果", "失败原因", "操作时间", "审核状态")
            data = []
            for r in rows:
                review_text = update_records.REVIEW_TEXT.get(
                    r["review_status"], r["review_status"])
                data.append((
                    r["shop_name"], r["order_tid"], r["old_address"],
                    r["new_address"],
                    "成功" if r["result"] == "success" else "失败",
                    r["fail_reason"], r["op_time"], review_text))
            path = self._ask_export_path(
                f"地址更新记录_{datetime.now():%Y%m%d_%H%M%S}.xlsx")
            if not path:
                return
            excel_export.write_xlsx(path, headers, data, sheet_name="地址更新记录")
            log(f"[+] 已导出地址更新记录 {len(data)} 条 -> {path}")
            messagebox.showinfo("导出完成",
                                f"已导出 {len(data)} 条记录到：\n{path}")
        except Exception as e:
            import traceback
            log(traceback.format_exc())
            messagebox.showerror("导出失败", f"导出地址更新记录失败：{e}")

    def export_verify_records(self):
        """地址核对记录：按当前查询条件导出全部匹配记录为 .xlsx。"""
        try:
            flt = self._v_filters()
            total = address_verify.count_results(**flt)
            rows = (address_verify.query_results(limit=total, offset=0, **flt)
                    if total else [])
            headers = self.V_COLS
            data = []
            for r in rows:
                review_text = address_verify.REVIEW_TEXT.get(
                    r["review_status"], r["review_status"])
                data.append((
                    r["shop"], r["tid"], r["merchant_addr"], r["upstream_addr"],
                    r["result"], r["memo"],
                    (r.get("readback") or address_verify.READBACK_NONE),
                    r["ts"], review_text))
            path = self._ask_export_path(
                f"地址核对记录_{datetime.now():%Y%m%d_%H%M%S}.xlsx")
            if not path:
                return
            excel_export.write_xlsx(path, headers, data, sheet_name="地址核对记录")
            log(f"[+] 已导出地址核对记录 {len(data)} 条 -> {path}")
            messagebox.showinfo("导出完成",
                                f"已导出 {len(data)} 条记录到：\n{path}")
        except Exception as e:
            import traceback
            log(traceback.format_exc())
            messagebox.showerror("导出失败", f"导出地址核对记录失败：{e}")

    # ---------- 双击订单号单元格复制 ----------
    def _flash_toast(self, x_root: int, y_root: int, text: str):
        """在鼠标位置短暂显示一条提示（约 1.1 秒后自动消失）。"""
        try:
            top = tk.Toplevel(self.root)
            top.wm_overrideredirect(True)
            try:
                top.attributes("-topmost", True)
            except tk.TclError:
                pass
            tk.Label(top, text=text, bg="#1e293b", fg="#ffffff",
                     padx=10, pady=5, font=("Helvetica", 10)).pack()
            top.wm_geometry(f"+{x_root + 12}+{y_root + 14}")

            def _close():
                try:
                    if top.winfo_exists():
                        top.destroy()
                except tk.TclError:
                    pass

            self.root.after(1100, _close)
        except Exception:
            pass

    def _copy_order_cell_if_dblclick(self, tree, event, order_header: str) -> bool:
        """兼容既有调用：双击「订单号」列复制。"""
        return self._copy_cell_if_dblclick(tree, event, order_header,
                                           label="订单号")

    def _copy_cell_if_dblclick(self, tree, event, headers, label: str = "") -> bool:
        """若双击落在 headers 指定的列且单元格非空，则复制其文本并提示。

        - headers 可为单个列名，或列名元组/列表/集合；
        - 仅当单元格区域为 cell 且列名命中 headers 时处理；
        - 空值（或占位符 "-"）不写入剪贴板，但仍返回 True 以吞掉该列的双击；
        - 其他列返回 False，交回原有双击逻辑处理。
        """
        try:
            region = tree.identify("region", event.x, event.y)
            if region != "cell":
                return False
            col = tree.identify_column(event.x)
            if not col.startswith("#") or not col[1:].isdigit():
                return False
            cols = list(tree["columns"])
            idx = int(col[1:]) - 1
            if not (0 <= idx < len(cols)):
                return False
            targets = (headers if isinstance(headers, (tuple, list, set, frozenset))
                       else (headers,))
            if cols[idx] not in targets:
                return False
            iid = tree.identify_row(event.y)
            if not iid:
                return False
            text = tree.set(iid, col)
            text = "" if text is None else str(text).strip()
            # 空数据：不复制、不报错，仅吞掉双击
            if not text or text == "-":
                return True
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            # 长地址完整展示会撑爆提示框，这里只显示列名+简短预览
            preview = text if len(text) <= 20 else text[:20] + "…"
            self._flash_toast(event.x_root, event.y_root,
                              f"已复制{label or cols[idx]}：{preview}")
            return True
        except tk.TclError:
            return False

    def _checked_ids(self) -> list[int]:
        return [int(i) for i in self.ur_checked
                if self.ur_tree.exists(i)]

    def batch_approve(self):
        ids = self._checked_ids()
        if not ids:
            messagebox.showinfo("提示", "请先勾选要审核的记录（点表格勾选列，或点击表头方框全选）")
            return
        if not messagebox.askyesno("批量审核通过",
                                   f"确认将勾选的 {len(ids)} 条记录审核为「已通过」？"):
            return
        update_records.batch_review(ids, update_records.REVIEW_APPROVED)
        log(f"[+] 批量审核通过 {len(ids)} 条")
        self.query_update_records()

    def batch_reject(self):
        ids = self._checked_ids()
        if not ids:
            messagebox.showinfo("提示", "请先勾选要审核的记录（点表格第一列）")
            return
        note = simpledialog.askstring(
            "批量审核驳回",
            f"将勾选的 {len(ids)} 条记录审核为「已驳回」。\n审核意见（允许为空）：",
            parent=self.root)
        if note is None:
            return
        n = update_records.batch_review(ids, update_records.REVIEW_REJECTED,
                                        note=(note or "").strip())
        log(f"[+] 批量审核驳回 {n} 条")
        self.query_update_records()

    # ==================== 经营诊断明细（首次品退 / 未及时揽收） ====================
    DIAG_DATE_OPTIONS = ["全部", "今日", "昨日", "近7天", "近30天"]

    def _diag_display_cols(self, module: str) -> list:
        """表格展示列顺序：店铺名称 -> 模块数据列（订单编号后紧跟处理状态/备注） -> 实时日期。"""
        cols = ["店铺名称"]
        inserted = False
        for c in diagnosis.column_headers(module):
            cols.append(c)
            if c == "订单编号":
                cols.extend(["处理状态", "备注"])
                inserted = True
        if not inserted:
            # 极端兜底：模块无「订单编号」列时，处理状态/备注放在数据列之后
            cols.extend(["处理状态", "备注"])
        cols.append("实时日期")
        return cols

    def _build_diagnosis_tab(self, module: str, f):
        st = {
            "module": module, "scope": f"diagnosis_{module}",
            "running": False, "checked": set(),
            "page": 1, "total": 0,
        }
        self._diag[module] = st

        # ---------- 采集配置 ----------
        ctrl = ttk.LabelFrame(f, text="采集配置", padding=(14, 10))
        ctrl.pack(fill=tk.X, padx=14, pady=(8, 6))

        ttk.Label(ctrl, text="雀手账号").grid(row=0, column=0, sticky=tk.E, padx=(4, 6), pady=4)
        st["qz"] = MultiSelect(ctrl, width=22, placeholder="请选择已登录账号（可多选）",
                               on_change=lambda: self._diag_refresh_shops(module))
        st["qz"].widget().grid(row=0, column=1, sticky=tk.W, padx=(0, 18))
        ttk.Label(ctrl, text="店铺").grid(row=0, column=2, sticky=tk.E, padx=(4, 6), pady=4)
        st["shop"] = MultiSelect(ctrl, width=28, placeholder="请选择店铺（可多选/全选）")
        st["shop"].widget().grid(row=0, column=3, sticky=tk.W)

        # 操作按钮（第二行，去除开始/结束日期，采集范围内部默认最近 30 天）
        btn_row = ttk.Frame(ctrl)
        btn_row.grid(row=1, column=0, columnspan=4, sticky=tk.W, padx=4, pady=4)
        st["start_btn"] = ttk.Button(btn_row, text="▶  开始采集", style="Accent.TButton",
                                     command=lambda: self._diag_start(module))
        st["start_btn"].pack(side=tk.LEFT, padx=(0, 8))
        st["stop_btn"] = ttk.Button(btn_row, text="■  停止采集", style="Danger.TButton",
                                    state=tk.DISABLED,
                                    command=lambda: self._diag_stop(module))
        st["stop_btn"].pack(side=tk.LEFT)

        st["status"] = tk.Label(ctrl, text="", fg=COLOR_MUTED, anchor=tk.W,
                                justify=tk.LEFT, bg=COLOR_BG)
        st["status"].grid(row=2, column=0, columnspan=4, padx=6, pady=(0, 4), sticky=tk.W)

        ttk.Label(f, text="说明：采集接口每完成一次调用自动等待 30 秒以避免风控；"
                          "当天重复采集会先清除当天旧数据再重新爬取；处理状态/备注按订单号继承。",
                  style="Muted.TLabel").pack(anchor=tk.W, padx=18, pady=(0, 4))

        # ---------- 查询过滤 ----------
        title = diagnosis.module_title(module)
        filt = ttk.LabelFrame(f, text=f"{title} · 查询过滤", padding=(14, 10))
        filt.pack(fill=tk.X, padx=14, pady=(2, 6))
        for col in (1, 3, 5):
            filt.columnconfigure(col, weight=1, uniform=f"dg_{module}")

        def _lab(text, row, col):
            ttk.Label(filt, text=text, width=8, anchor=tk.E).grid(
                row=row, column=col, padx=(4, 8), pady=4, sticky=tk.E)

        _lab("店铺名称", 0, 0)
        st["f_shop"] = ttk.Combobox(filt, state="readonly")
        st["f_shop"].set("全部")
        st["f_shop"].grid(row=0, column=1, padx=(0, 24), pady=4, sticky=tk.EW)
        _lab("订单编号", 0, 2)
        st["f_tid"] = ttk.Entry(filt)
        st["f_tid"].grid(row=0, column=3, padx=(0, 24), pady=4, sticky=tk.EW)
        _lab("爬取日期", 0, 4)
        st["f_date"] = ttk.Combobox(filt, state="readonly", values=self.DIAG_DATE_OPTIONS)
        st["f_date"].set("全部")
        st["f_date"].grid(row=0, column=5, pady=4, sticky=tk.EW)

        _lab("处理状态", 1, 0)
        st["f_status"] = ttk.Combobox(
            filt, state="readonly",
            values=["全部"] + list(diagnosis.PROCESS_STATUSES))
        st["f_status"].set("全部")
        st["f_status"].grid(row=1, column=1, padx=(0, 24), pady=4, sticky=tk.EW)

        btn_row = ttk.Frame(filt)
        btn_row.grid(row=2, column=0, columnspan=6, pady=(8, 0), sticky=tk.EW)
        ttk.Button(btn_row, text="批量设为可处理", style="Accent.TButton",
                   command=lambda: self._diag_batch_status(
                       module, diagnosis.STATUS_PROCESSABLE)).pack(side=tk.LEFT)
        ttk.Button(btn_row, text="批量设为不可处理", style="Danger.TButton",
                   command=lambda: self._diag_batch_status(
                       module, diagnosis.STATUS_UNPROCESSABLE)).pack(side=tk.LEFT, padx=(10, 0))
        ttk.Button(btn_row, text="查 询", style="Query.TButton",
                   command=lambda: self._diag_reset_query(module)).pack(side=tk.RIGHT)

        # ---------- 分页条 ----------
        pager = ttk.Frame(f)
        pager.pack(side=tk.BOTTOM, fill=tk.X, padx=14, pady=(2, 10))
        st["page_size"] = self.DEFAULT_PAGE_SIZE
        st["page_size_var"] = tk.StringVar(value=f"{self.DEFAULT_PAGE_SIZE}条/页")
        _ps = ttk.Combobox(
            pager, state="readonly", width=9,
            values=[f"{n}条/页" for n in self.PAGE_SIZE_OPTIONS],
            textvariable=st["page_size_var"])
        _ps.pack(side=tk.LEFT, padx=(0, 6))
        _ps.bind("<<ComboboxSelected>>", lambda e: self._diag_page_size(module))
        st["page_info"] = ttk.Label(pager, text="共 0 条 · 已勾选 0 条",
                                    style="Muted.TLabel")
        st["page_info"].pack(side=tk.RIGHT, padx=(10, 2))
        pbox = ttk.Frame(pager)
        pbox.pack(side=tk.RIGHT)
        for text, cmd, w in (("首页", lambda: self._diag_goto(module, 1), 6),
                             ("上一页", lambda: self._diag_goto(module, st["page"] - 1), 7)):
            ttk.Button(pbox, text=text, command=cmd, width=w,
                       style="Ghost.TButton").pack(side=tk.LEFT, padx=(0, 4))
        st["page_no"] = ttk.Label(pbox, text="第 1/1 页", style="Muted.TLabel")
        st["page_no"].pack(side=tk.LEFT, padx=4)
        for text, cmd, w in (("下一页", lambda: self._diag_goto(module, st["page"] + 1), 7),
                             ("末页", lambda: self._diag_goto(module, 10 ** 9), 6)):
            ttk.Button(pbox, text=text, command=cmd, width=w,
                       style="Ghost.TButton").pack(side=tk.LEFT, padx=(4, 0))

        # ---------- 表格（列较多：固定列宽 + 横向滚动） ----------
        cols = self._diag_display_cols(module)
        # 关键：Treeview 的列宽之和（请求宽度）远大于窗口，若向上传播会把整个
        # Notebook/根窗口撑出可视区（表现为白屏/看不了）。这里用固定高度的容器
        # 承载表格并关闭尺寸传播，让表格尺寸由窗口决定、内部横向滚动。
        tree_wrap = ttk.Frame(f, height=320)
        tree_wrap.pack(fill=tk.BOTH, expand=True, padx=14, pady=(0, 2))
        tree_wrap.grid_propagate(False)
        tree_wrap.pack_propagate(False)
        tree = ttk.Treeview(tree_wrap, columns=cols, show="tree headings",
                            height=10, selectmode="none")
        st["tree"] = tree
        st["chk_off"] = _make_check_img(None)
        st["chk_on"] = _make_check_img(COLOR_CHECK_ON)

        def toggle_all():
            if (len(self._diag_checked(module)) >= len(tree.get_children())
                    and tree.get_children()):
                self._diag_check_none(module)
            else:
                self._diag_check_all(module)

        tree.heading("#0", image=st["chk_off"], text="", command=toggle_all)
        tree.column("#0", width=44, minwidth=44, stretch=False, anchor=tk.CENTER)
        for c in cols:
            if c == "商品":
                w = 240
            elif c == "商品SKU":
                w = 220
            elif c in ("实时日期", "处理状态"):
                w = 120
            else:
                w = 150
            tree.heading(c, text=c, anchor=tk.CENTER)
            tree.column(c, width=w, minwidth=80, stretch=False,
                        anchor=(tk.CENTER if c in ("处理状态", "实时日期") else tk.W))
        vsb = ttk.Scrollbar(tree_wrap, orient="vertical", command=tree.yview)
        hsb = ttk.Scrollbar(tree_wrap, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        tree_wrap.rowconfigure(0, weight=1)
        tree_wrap.columnconfigure(0, weight=1)
        tree.tag_configure("even", background=COLOR_PANEL)
        tree.tag_configure("odd", background="#f7fafc")
        tree.tag_configure("marked", background=COLOR_ROW_MARK,
                           foreground=COLOR_ROW_MARK_FG)
        tree.bind("<ButtonRelease-1>", lambda e: self._diag_row_click(module, e))
        tree.bind("<Double-1>", lambda e: self._diag_double_click(module, e))
        tree.bind("<Motion>", lambda e: self._show_cell_tip(
            tree, f"_diag_tip_{module}", e, len(cols)))
        tree.bind("<Leave>", lambda e: self._schedule_hide_tip(f"_diag_tip_{module}"))

    def refresh_diagnosis_filters_all(self):
        """刷新两个经营诊断页签的「雀手账号 / 店铺」可选项。

        登录状态、账号或店铺配置变化后必须调用，否则下拉仍是初始化（登录前）
        计算出的空列表，用户会看到「看不到任何雀手账号/店铺」。
        """
        for module in (diagnosis.MODULE_FST_REFUND, diagnosis.MODULE_PICKUP):
            try:
                self.refresh_diagnosis_filters(module)
            except Exception:
                pass

    def refresh_diagnosis_filters(self, module: str):
        st = self._diag[module]
        st["qz"].set_options(list(store.get_logged_in_qz_accounts().keys()))
        self._diag_refresh_shops(module)
        shop_values = ["全部"] + diagnosis.distinct_shops(module)
        st["f_shop"]["values"] = shop_values
        if st["f_shop"].get() not in shop_values:
            st["f_shop"].set("全部")

    def _diag_refresh_shops(self, module: str):
        st = self._diag[module]
        qzs = st["qz"].get()
        data = store.load_store()
        qn_accounts = store.get_qn_accounts()
        shops = []
        for q in qzs:
            for name, item in (data.get("shops", {}).get(q, {}) or {}).items():
                qn = (item.get("qn_account") or "").strip()
                if qn and qn_accounts.get(qn, {}).get("login_ok") and name not in shops:
                    shops.append(name)
        st["shop"].set_options(shops)

    def _diag_build_pairs(self, module: str) -> list:
        st = self._diag[module]
        qzs = st["qz"].get()
        shop_sel = set(st["shop"].get())
        data = store.load_store()
        qn_accounts = store.get_qn_accounts()
        pairs = []
        for q in qzs:
            for name, item in (data.get("shops", {}).get(q, {}) or {}).items():
                if shop_sel and name not in shop_sel:
                    continue
                qn = (item.get("qn_account") or "").strip()
                if qn and qn_accounts.get(qn, {}).get("login_ok"):
                    pairs.append({"qz": q, "shop": name, "qn": qn,
                                  "shop_id": str(item.get("shopId", "") or "")})
        return pairs

    def _diag_set_status(self, module: str, text: str, fg: str = COLOR_MUTED):
        try:
            self._diag[module]["status"].config(text=text, fg=fg)
        except Exception:
            pass

    def _diag_start(self, module: str):
        st = self._diag[module]
        if st.get("running"):
            return
        reset_stop(st["scope"])
        if not st["shop"].get():
            messagebox.showinfo("提示", "请先在【店铺】中选择要采集的店铺（可全选）")
            return
        pairs = self._diag_build_pairs(module)
        if not pairs:
            messagebox.showinfo("提示", "没有可采集的「已配置千牛账号且已登录」的店铺")
            return
        # 不再提供开始/结束日期输入：每次只采集「前 1 天」（昨天）这一天。
        # 注意：实测该接口 endDate=当天 会返回空组件（data 只有 componentId，
        # 无 dataSource/list）；结束日期必须取「昨天或更早」才能返回明细数据。
        y_ymd = (datetime.now() - timedelta(days=1)).strftime("%Y%m%d")
        s_ymd = y_ymd
        e_ymd = y_ymd

        st["running"] = True
        st["start_btn"].config(state=tk.DISABLED)
        st["stop_btn"].config(state=tk.NORMAL)
        self._diag_set_status(module, "正在采集…", COLOR_MUTED)

        def on_progress(shop, page_no, cnt, written, total):
            try:
                self.root.after(0, lambda s=shop, p=page_no, w=written, t=total:
                                self._diag_set_status(
                                    module,
                                    f"正在采集：{s} 第 {p} 页（{w}/{t}）…", COLOR_MUTED))
            except Exception:
                pass

        def work():
            set_scope(st["scope"])
            end_text, end_fg = "采集完成", "#0a7a2f"
            try:
                result = diagnosis_collect.collect(
                    pairs, module, s_ymd, e_ymd, st["scope"],
                    page_size=10, on_progress=on_progress)
                end_text = (f"✓ 采集完成：{len(pairs)} 个店铺，"
                            f"写入 {result.get('written', 0)} 条")
            except TaskStoppedException:
                end_text, end_fg = "已停止", "#c00"
                log(f"[采集] [*] {diagnosis.module_title(module)}采集已被用户停止")
            except Exception as e:
                import traceback
                log(f"[采集] [!] {diagnosis.module_title(module)}采集异常: {e}")
                log(traceback.format_exc())
                end_text, end_fg = f"✗ 采集异常：{e}", "#c00"
            finally:
                try:
                    self.root.after(0, lambda t=end_text, c=end_fg:
                                    self._diag_finished(module, t, c))
                except Exception:
                    pass

        self._bg(work, None)

    def _diag_finished(self, module: str, text: str, fg: str):
        st = self._diag[module]
        st["running"] = False
        st["start_btn"].config(state=tk.NORMAL)
        st["stop_btn"].config(state=tk.DISABLED)
        self._diag_set_status(module, text, fg)
        self.refresh_diagnosis_filters(module)
        self.query_diagnosis(module)

    def _diag_stop(self, module: str):
        st = self._diag[module]
        request_stop(st["scope"])
        st["stop_btn"].config(state=tk.DISABLED)
        self._diag_set_status(module, "正在停止…（当前请求完成后退回）", "#c00")

    @staticmethod
    def _diag_date_range(text: str) -> tuple:
        now = datetime.now()
        if text == "今日":
            return now.strftime("%Y-%m-%d"), now.strftime("%Y-%m-%d")
        if text == "昨日":
            y = now - timedelta(days=1)
            return y.strftime("%Y-%m-%d"), y.strftime("%Y-%m-%d")
        if text == "近7天":
            return ((now - timedelta(days=6)).strftime("%Y-%m-%d"),
                    now.strftime("%Y-%m-%d"))
        if text == "近30天":
            return ((now - timedelta(days=29)).strftime("%Y-%m-%d"),
                    now.strftime("%Y-%m-%d"))
        return "", ""

    def _diag_filters(self, module: str) -> dict:
        st = self._diag[module]
        shop = st["f_shop"].get()
        shop = "" if shop in ("", "全部") else shop
        status = st["f_status"].get()
        status = "" if status in ("", "全部") else status
        ds, de = self._diag_date_range(st["f_date"].get())
        return dict(shop=shop, order_tid=st["f_tid"].get().strip(),
                    crawl_date_start=ds, crawl_date_end=de,
                    process_status=status)

    def _diag_reset_query(self, module: str):
        self._diag[module]["page"] = 1
        self.query_diagnosis(module)

    def _diag_page_size(self, module: str, _event=None):
        st = self._diag[module]
        try:
            st["page_size"] = int(str(st["page_size_var"].get())
                                  .replace("条/页", "").strip())
        except Exception:
            st["page_size"] = self.DEFAULT_PAGE_SIZE
        st["page"] = 1
        self.query_diagnosis(module)

    def _diag_goto(self, module: str, page: int):
        import math
        st = self._diag[module]
        total_pages = max(1, math.ceil(st["total"] / st["page_size"]))
        st["page"] = max(1, min(page, total_pages))
        self.query_diagnosis(module)

    def query_diagnosis(self, module: str):
        import math
        st = self._diag[module]
        # 先同步「店铺名称」下拉（保留当前选择），确保新店铺在查询/翻页时即时可见
        self._sync_shop_choice(st["f_shop"], diagnosis.distinct_shops(module))
        flt = self._diag_filters(module)
        st["total"] = diagnosis.count_records(module, **flt)
        total_pages = max(1, math.ceil(st["total"] / st["page_size"]))
        st["page"] = max(1, min(st["page"], total_pages))
        rows = diagnosis.query_records(
            module, limit=st["page_size"],
            offset=(st["page"] - 1) * st["page_size"], **flt)

        tree = st["tree"]
        for i in tree.get_children():
            tree.delete(i)
        page_ids = {str(r["id"]) for r in rows}
        st["checked"] &= page_ids
        display_cols = self._diag_display_cols(module)
        for idx, r in enumerate(rows):
            iid = str(r["id"])
            payload = r.get("payload") or {}
            cell = {
                "店铺名称": r["shop_name"] or "",
                "实时日期": r["crawl_date"] or "",
                "处理状态": r["process_status"] or diagnosis.STATUS_PROCESSABLE,
                "备注": r["note"] or "",
            }
            for h in diagnosis.column_headers(module):
                v = payload.get(h)
                cell[h] = "-" if v in (None, "") else v
            values = [cell.get(c, "") for c in display_cols]
            tree.insert("", tk.END, iid=iid,
                        image=(st["chk_on"] if iid in st["checked"]
                               else st["chk_off"]),
                        values=tuple(values),
                        tags=("odd" if idx % 2 else "even",))
        checked_n = len(self._diag_checked(module))
        st["page_no"].config(text=f"第 {st['page']}/{total_pages} 页")
        st["page_info"].config(
            text=f"共 {st['total']} 条 · 每页 {st['page_size']} 条 · "
                 f"已勾选 {checked_n} 条")
        self._diag_sync_heading(module)

    def _diag_checked(self, module: str) -> list:
        st = self._diag[module]
        return [int(i) for i in st["checked"] if st["tree"].exists(i)]

    def _diag_check_all(self, module: str):
        st = self._diag[module]
        for iid in st["tree"].get_children():
            st["checked"].add(iid)
            st["tree"].item(iid, image=st["chk_on"])
        self._diag_update_count(module)

    def _diag_check_none(self, module: str):
        st = self._diag[module]
        st["checked"].clear()
        for iid in st["tree"].get_children():
            st["tree"].item(iid, image=st["chk_off"])
        self._diag_update_count(module)

    def _diag_update_count(self, module: str):
        st = self._diag[module]
        st["page_info"].config(
            text=st["page_info"].cget("text").rsplit(" · 已勾选", 1)[0]
            + f" · 已勾选 {len(self._diag_checked(module))} 条")
        self._diag_sync_heading(module)

    def _diag_sync_heading(self, module: str):
        st = self._diag[module]
        children = st["tree"].get_children()
        all_checked = bool(children) and len(self._diag_checked(module)) >= len(children)
        st["tree"].heading("#0", image=(st["chk_on"] if all_checked else st["chk_off"]),
                           text="")

    def _diag_row_click(self, module: str, event):
        st = self._diag[module]
        tree = st["tree"]
        iid = tree.identify_row(event.y)
        if not iid:
            return
        self._mark_tree_row(tree, iid)
        col = tree.identify_column(event.x)
        if col == "#0":
            if iid in st["checked"]:
                st["checked"].discard(iid)
                tree.item(iid, image=st["chk_off"])
            else:
                st["checked"].add(iid)
                tree.item(iid, image=st["chk_on"])
            self._diag_update_count(module)
            return
        if tree.identify("region", event.x, event.y) != "cell":
            return
        cols = tree["columns"]
        idx = int(col[1:]) - 1
        if 0 <= idx < len(cols) and cols[idx] == "处理状态":
            self._schedule_hide_tip(f"_diag_tip_{module}")
            new = diagnosis.toggle_status(module, int(iid))
            if new:
                tree.set(iid, "处理状态", new)
                log(f"[+] 记录 {iid} 处理状态切换为「{new}」")

    def _diag_double_click(self, module: str, event):
        st = self._diag[module]
        tree = st["tree"]
        if self._copy_order_cell_if_dblclick(tree, event, "订单编号"):
            return
        iid = tree.identify_row(event.y)
        if not iid:
            return
        col = tree.identify_column(event.x)
        if col == "#0":
            return
        cols = tree["columns"]
        idx = int(col[1:]) - 1
        if not (0 <= idx < len(cols)):
            return
        header = cols[idx]
        if header == "处理状态":
            new = diagnosis.toggle_status(module, int(iid))
            if new:
                tree.set(iid, "处理状态", new)
            return
        if header == "备注":
            rec = diagnosis.get_record(module, int(iid)) or {}
            note = simpledialog.askstring(
                "编辑备注",
                f"订单 {rec.get('order_tid', '')} 的备注：",
                initialvalue=rec.get("note", "") or "", parent=self.root)
            if note is None:
                return
            diagnosis.set_note(module, int(iid), note.strip())
            tree.set(iid, "备注", note.strip())
            log(f"[+] 记录 {iid} 备注已更新")

    def _diag_batch_status(self, module: str, status: str):
        ids = self._diag_checked(module)
        if not ids:
            messagebox.showinfo("提示", "请先勾选要设置的记录（点表格勾选列，或点击表头方框全选）")
            return
        label = "可处理" if status == diagnosis.STATUS_PROCESSABLE else "不可处理"
        if not messagebox.askyesno(
                "批量设置处理状态",
                f"确认将勾选的 {len(ids)} 条记录处理状态设为「{label}」？"):
            return
        n = diagnosis.set_status(module, ids, status)
        log(f"[+] {diagnosis.module_title(module)}：{n} 条记录处理状态设为「{label}」")
        self.query_diagnosis(module)

    # ==================== 通知消费（日志已改为按天写文件，界面不再展示） ====================
    def consume_log(self):
        self._flush_notifications()
        self.root.after(300, self.consume_log)

    # ==================== 线程工具 ====================
    def _bg(self, fn, on_done=None):
        def wrapper():
            try:
                fn()
            except TaskStoppedException:
                log("[!] 任务已被用户停止")
            except Exception as e:
                log(f"[!] 执行异常: {e}")
                import traceback
                log(traceback.format_exc())
            finally:
                if on_done:
                    try:
                        self.root.after(0, on_done)
                    except Exception:
                        pass
        threading.Thread(target=wrapper, daemon=True).start()

    def on_close(self):
        try:
            self._closing = True
            STOP_EVENT.set()
            self.monitor.stop()
        except Exception:
            pass
        self.root.destroy()


class RedoDialog:
    """人工重做弹窗：展示订单信息，输入/修改新退货地址。"""

    def __init__(self, parent, rec: dict):
        self.confirmed = False
        self.new_address = ""
        self.top = tk.Toplevel(parent)
        self.top.title("人工重做 · 地址更新")
        self.top.geometry("640x480")
        self.top.configure(bg=COLOR_BG)
        self.top.grab_set()

        frm = ttk.Frame(self.top, padding=18)
        frm.pack(fill=tk.BOTH, expand=True)

        info = ttk.LabelFrame(frm, text="订单信息", padding=12)
        info.pack(fill=tk.X)
        ttk.Label(info, text=f"订单号：{rec.get('order_tid', '')}",
                  style="Card.TLabel").pack(anchor=tk.W)
        ttk.Label(info, text=f"店铺：{rec.get('qz_account', '')} / "
                             f"{rec.get('shop_name', '')}",
                  style="Card.TLabel").pack(anchor=tk.W)
        ttk.Label(info, text=f"上次结果："
                             f"{'成功' if rec.get('result') == 'success' else '失败'}"
                             f"{'（' + rec.get('fail_reason', '') + '）' if rec.get('fail_reason') else ''}",
                  style="Card.TLabel").pack(anchor=tk.W)
        ttk.Label(info, text=f"千牛地址：{rec.get('old_address', '') or '（未记录）'}",
                  style="Card.TLabel", wraplength=580).pack(anchor=tk.W, pady=(4, 0))

        addr = ttk.LabelFrame(frm, text="新的退货地址（必填）", padding=12)
        addr.pack(fill=tk.BOTH, expand=True, pady=(12, 0))
        self.addr_text = tk.Text(
            addr, height=5, wrap=tk.WORD, relief="flat",
            bg="#ffffff", fg="#111111", insertbackground="#111111",
            selectbackground="#bcd7f5", selectforeground="#111111",
            padx=8, pady=6)
        self.addr_text.pack(fill=tk.BOTH, expand=True)
        # 默认回填上次使用的新地址，用户可直接修改
        self.addr_text.insert("1.0", rec.get("new_address", "") or "")
        self.addr_text.focus_set()
        ttk.Label(addr, text="提示：生产环境操作，同订单号地址更新次数有限，请仔细核对地址。",
                  style="Muted.TLabel").pack(anchor=tk.W, pady=(6, 0))

        footer = ttk.Frame(self.top, padding=(18, 6, 18, 14))
        footer.pack(side=tk.BOTTOM, fill=tk.X)
        ttk.Button(footer, text="确认重做", command=self.confirm,
                   style="Accent.TButton").pack(side=tk.RIGHT)
        ttk.Button(footer, text="取消", command=self.top.destroy).pack(
            side=tk.RIGHT, padx=(0, 10))

    def confirm(self):
        self.new_address = self.addr_text.get("1.0", tk.END).strip()
        if not self.new_address:
            messagebox.showwarning("提示", "请输入新的退货地址", parent=self.top)
            return
        self.confirmed = True
        self.top.destroy()


class SettingsDialog:
    def __init__(self, parent, on_saved=None):
        self.on_saved = on_saved
        self.top = tk.Toplevel(parent)
        self.top.title("设置")
        # 按屏幕可用高度自适应，避免底部按钮被裁切（保存/取消固定在底部）
        sw = self.top.winfo_screenwidth()
        sh = self.top.winfo_screenheight()
        w = max(700, min(780, sw - 160))
        h = max(560, min(640, sh - 180))
        self.top.geometry(f"{w}x{h}")
        self.top.minsize(min(700, w), min(540, h))
        self.top.configure(bg=COLOR_BG)
        self.top.grab_set()
        s = store.get_settings()
        llm = s.get("llm", {})

        # 底部操作栏先占位，避免窗口高度不足时保存/取消被内容顶出可视区域
        footer = ttk.Frame(self.top, padding=(18, 6, 18, 14))
        footer.pack(side=tk.BOTTOM, fill=tk.X)
        ttk.Button(footer, text="保存", command=self.save,
                   style="Accent.TButton").pack(side=tk.RIGHT)
        ttk.Button(footer, text="取消", command=self.top.destroy).pack(
            side=tk.RIGHT, padx=(0, 10))

        frm = ttk.Frame(self.top, padding=18)
        frm.pack(fill=tk.BOTH, expand=True)

        basic = ttk.LabelFrame(frm, text="浏览器与监测", padding=14)
        basic.pack(fill=tk.X, pady=(0, 12))
        self.chrome = tk.StringVar(value=s.get("chrome_path", ""))
        ttk.Label(basic, text="Chrome 程序路径").grid(row=0, column=0, sticky=tk.W, pady=6)
        ttk.Entry(basic, textvariable=self.chrome, width=52).grid(
            row=0, column=1, sticky="we", padx=(8, 0))
        self.interval = tk.StringVar(value=str(s.get("monitor_interval_min", 10)))
        ttk.Label(basic, text="雀手监测间隔（分钟）").grid(row=1, column=0, sticky=tk.W, pady=6)
        ttk.Entry(basic, textvariable=self.interval, width=10).grid(
            row=1, column=1, sticky=tk.W, padx=(8, 0))
        self.qn_interval = tk.StringVar(value=str(s.get("qn_monitor_interval_min", 30)))
        ttk.Label(basic, text="千牛监测间隔（分钟）").grid(row=2, column=0, sticky=tk.W, pady=6)
        ttk.Entry(basic, textvariable=self.qn_interval, width=10).grid(
            row=2, column=1, sticky=tk.W, padx=(8, 0))
        ttk.Label(basic, text="提示：定时监测始终开启，雀手 / 千牛按以上间隔自动检查登录状态。",
                  style="Muted.TLabel").grid(row=3, column=0, columnspan=2,
                                             sticky=tk.W, pady=(8, 0))
        basic.columnconfigure(1, weight=1)

        llmf = ttk.LabelFrame(frm, text="大模型（地址一致性判断）", padding=14)
        llmf.pack(fill=tk.X, pady=(0, 12))
        self.base_url = tk.StringVar(value=llm.get("base_url", ""))
        self.api_key = tk.StringVar(value=llm.get("api_key", ""))
        self.model = tk.StringVar(value=llm.get("model", ""))
        ttk.Label(llmf, text="base_url").grid(row=0, column=0, sticky=tk.W, pady=6)
        ttk.Entry(llmf, textvariable=self.base_url, width=52).grid(
            row=0, column=1, sticky="we", padx=(8, 0))
        ttk.Label(llmf, text="api_key").grid(row=1, column=0, sticky=tk.W, pady=6)
        ttk.Entry(llmf, textvariable=self.api_key, width=52, show="*").grid(
            row=1, column=1, sticky="we", padx=(8, 0))
        ttk.Label(llmf, text="model").grid(row=2, column=0, sticky=tk.W, pady=6)
        ttk.Entry(llmf, textvariable=self.model, width=52).grid(
            row=2, column=1, sticky="we", padx=(8, 0))
        ttk.Label(llmf, text="提示：api_key 也可通过环境变量 QZ_LLM_API_KEY 注入，环境变量优先级更高。",
                  style="Muted.TLabel").grid(row=3, column=0, columnspan=2, sticky=tk.W,
                                             pady=(8, 0))
        test_row = ttk.Frame(llmf)
        test_row.grid(row=4, column=0, columnspan=2, sticky="we", pady=(10, 0))
        self.llm_test_btn = ttk.Button(test_row, text="测试连通性",
                                       command=self.test_llm)
        self.llm_test_btn.pack(side=tk.LEFT)
        self.llm_test_status = tk.Label(test_row, text="", anchor=tk.W, justify=tk.LEFT,
                                        bg=COLOR_BG, wraplength=520)
        self.llm_test_status.pack(side=tk.LEFT, padx=(12, 0), fill=tk.X, expand=True)
        llmf.columnconfigure(1, weight=1)

    def test_llm(self):
        """用 hello 实际调用一次大模型，验证配置是否可用（后台线程，避免卡界面）。"""
        # 与运行时一致：环境变量优先于界面填写值
        base = (os.environ.get("QZ_LLM_BASE_URL", "").strip()
                or self.base_url.get().strip())
        key = (os.environ.get("QZ_LLM_API_KEY", "").strip()
               or self.api_key.get().strip())
        model = (os.environ.get("QZ_LLM_MODEL", "").strip()
                 or self.model.get().strip())

        self.llm_test_btn.config(state=tk.DISABLED)
        self.llm_test_status.config(text="测试中…", fg=COLOR_MUTED)

        def work():
            try:
                reply = address_verify.test_llm_connection(base, key, model)
                text = f"✓ 连通正常，模型回复：{reply[:80]}"
                color = "#0a7a2f"
            except Exception as e:
                text = f"✗ 测试失败：{e}"
                color = "#c00"

            def done():
                if not self.top.winfo_exists():
                    return
                self.llm_test_status.config(text=text, fg=color)
                self.llm_test_btn.config(state=tk.NORMAL)
            try:
                self.top.after(0, done)
            except Exception:
                pass
        threading.Thread(target=work, daemon=True).start()

    def save(self):
        try:
            interval = max(1, int(self.interval.get().strip() or 10))
            qn_interval = max(1, int(self.qn_interval.get().strip() or 30))
        except ValueError:
            messagebox.showinfo("提示", "监测间隔必须填写正整数（分钟）")
            return
        # 一次性原子写入，保存后重新打开界面/设置弹窗都会读取这份最新值
        store.save_settings_bundle(
            chrome_path=self.chrome.get().strip(),
            monitor_interval_min=interval,
            qn_monitor_interval_min=qn_interval,
            llm_base_url=self.base_url.get().strip(),
            llm_api_key=self.api_key.get().strip(),
            llm_model=self.model.get().strip(),
        )
        log("[+] 设置已保存（下次启动将自动读取本次配置）")
        self.top.destroy()
        if self.on_saved:
            try:
                self.on_saved()
            except Exception:
                pass


def main():
    root = tk.Tk()
    App(root)
    # macOS 下从终端启动时窗口可能不在前台，导致键盘事件无法进入输入框。
    # 将窗口短暂置顶并强制获取焦点，随后取消置顶，避免长期占用最前层。
    try:
        root.update_idletasks()
        root.deiconify()
        root.lift()
        root.attributes("-topmost", True)
        root.after(200, lambda: root.attributes("-topmost", False))
        root.focus_force()
    except Exception:
        pass
    root.mainloop()


if __name__ == "__main__":
    main()
