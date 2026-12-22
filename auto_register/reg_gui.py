#!/usr/bin/env python3
"""
預班自動登記 — 圖形介面

1. 月曆點選日期（可多選）→ 勾院區、白/夜 →「加入清單」。
   系統規定每人每天只能 1 班：同一天的多筆是「備選順序」，第一個成功就停。
2. 設定開放時間（上方時鐘是國家標準時間）
3. 按「開始排程」→ 程式詢問 ID / 密碼（只在這次有效，不存檔）
4. 時間一到（標準時間，不提早）：所有日期同時直接送出預約（診1 → 診2 → 備援）
"""
import calendar
import datetime as dt
import json
import queue
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

import check_settings
import reg_core as core
import reg_direct
import reg_fast

HERE = core.app_dir()
SAVE = HERE / "gui_settings.json"     # 只存清單與時間設定，不存 ID / 密碼
WEEK = "一二三四五六日"
APP_NAME = "預班自動登記 Pro"
APP_VERSION = "v2.2"
CLINIC_ORDERS = {
    "診1→診2→備援": ["診1", "診2", "備援"],     # 預設
    "診2→診1→備援": ["診2", "診1", "備援"],     # 有時候互換
}
DEFAULT_ORDER = "診1→診2→備援"
# 加入清單時可選的診別（決定這一列要試哪些診別、順序）
CLINIC_MODES = {
    "診1→診2→備援": ["診1", "診2", "備援"],
    "診2→診1→備援": ["診2", "診1", "備援"],
    "只要診1": ["診1"],
    "只要診2": ["診2"],
    "診1→診2（不要備援）": ["診1", "診2"],
    "診2→診1（不要備援）": ["診2", "診1"],
    "只要備援": ["備援"],
    "奇數日診1先／偶數日診2先": "ODDEVEN",
}
SWAP_ORDER = "診2→診1→備援"


class CredDialog(tk.Toplevel):
    """詢問 ID / 密碼，只回傳給呼叫者，不存任何地方。"""

    def __init__(self, master, uid=""):
        super().__init__(master)
        self.title(f"輸入 {uid} 的密碼（本次有效，不會記憶）" if uid else "輸入帳號密碼（本次有效，不會記憶）")
        self.resizable(False, False)
        self.result = None
        self.uid, self.pw = tk.StringVar(value=uid), tk.StringVar()
        f = ttk.Frame(self, padding=14)
        f.pack()
        ttk.Label(f, text="ID").grid(row=0, column=0, sticky="e", pady=4)
        e1 = ttk.Entry(f, textvariable=self.uid, width=24)
        e1.grid(row=0, column=1, pady=4)
        ttk.Label(f, text="密碼").grid(row=1, column=0, sticky="e", pady=4)
        e2 = ttk.Entry(f, textvariable=self.pw, show="●", width=24)
        e2.grid(row=1, column=1, pady=4)
        self.show = tk.BooleanVar(value=False)
        ttk.Checkbutton(f, text="顯示密碼（檢查用）", variable=self.show,
                        command=lambda: e2.config(show="" if self.show.get() else "●")).grid(row=2, column=1, sticky="w")
        self.preview = ttk.Label(f, foreground="#2c7a4b", font=("Consolas", 11))
        self.preview.grid(row=3, column=0, columnspan=2, sticky="w", pady=(6, 0))
        self.uid.trace_add("write", lambda *a: self._upd())
        self.pw.trace_add("write", lambda *a: self._upd())
        self.show.trace_add("write", lambda *a: self._upd())
        self._upd()
        b = ttk.Frame(f)
        b.grid(row=4, column=0, columnspan=2, pady=(8, 0))
        ttk.Button(b, text="確定", command=self._ok).pack(side="left", padx=4)
        ttk.Button(b, text="取消", command=self.destroy).pack(side="left", padx=4)
        e1.focus_set()
        e1.bind("<Return>", lambda e: e2.focus_set())
        e2.bind("<Return>", lambda e: self._ok())
        self.transient(master)
        self.grab_set()
        self.wait_window()

    def _upd(self):
        uid, pw = self.uid.get(), self.pw.get()
        shown = pw if self.show.get() else "●" * len(pw)
        warn = "  ⚠ 前後有空白" if uid != uid.strip() or pw != pw.strip() else ""
        self.preview.config(text=f"ID：[{uid.strip()}]\n密碼：[{shown}]（{len(pw)} 個字）{warn}")

    def _ok(self):
        if self.uid.get().strip() and self.pw.get():
            self.result = (self.uid.get().strip(), self.pw.get())
            self.destroy()


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"{APP_NAME} {APP_VERSION}")
        self.geometry("1240x860")
        self.minsize(1100, 700)
        self.q = queue.Queue()
        self.offset, self.offset_src = 0.0, "本機時間（尚未校時）"
        self.workers = []                     # 每個帳號一個執行緒
        self.creds = {}                       # 員編 -> 密碼，只在記憶體
        self.acct_state = {}                  # 員編 -> 排程狀態
        self.filter_uid = None                # 清單只顯示這個帳號（None＝全部）
        self.stop = threading.Event()
        self.row_items = []                   # 執行中：wish index -> tree item

        nxt = (dt.date.today().replace(day=1) + dt.timedelta(days=32)).replace(day=1)
        prev = nxt - dt.timedelta(days=1)
        self.year, self.month = tk.IntVar(value=nxt.year), tk.IntVar(value=nxt.month)
        self.picked = set()                   # 月曆上暫選的日期
        self.sys_dates = None                 # 系統公布的可排日期（None＝尚未讀取）
        self.sys_info = None
        self.wishes = []                      # [{date, site, shift, order}]
        self.site_vars = {s: tk.BooleanVar(value=(s == core.SITES[0])) for s in core.SITES}
        self.shift_vars = {s: tk.BooleanVar(value=(s == "白班")) for s in core.SHIFTS}
        self.backup_last = tk.BooleanVar(value=False)   # 加入時套用到那一列（依帳號各自設定）
        self.clinic_mode = tk.StringVar(value="診1→診2→備援")
        self.keep_order = tk.BooleanVar(value=True)     # 照清單順序送出
        self.sequential = tk.BooleanVar(value=True)     # 一次一班，完成後下一天
        self.url = tk.StringVar(value=core.DEFAULT_URL)
        self.open_time = tk.StringVar(value=f"{prev.year}-{prev.month:02d}-14 09:00:00")
        self.preload = tk.IntVar(value=40)
        self.advance = tk.IntVar(value=0)
        self.retry_sec = tk.IntVar(value=90)
        self.capture = tk.BooleanVar(value=True)
        self.mode = tk.StringVar(value="browser")       # browser＝瀏覽器模式；direct＝直接連線模式
        self.acc_id = tk.StringVar()           # 帳號密碼只在記憶體，不存檔
        self.acc_pw = tk.StringVar()
        self.acc_show = tk.BooleanVar(value=False)

        self._load()
        self._apply_theme()
        self._build()
        self._draw_calendar()
        self._refresh_list()
        self.after(100, self._tick)
        self.after(300, lambda: threading.Thread(target=self._sync, daemon=True).start())
        self.synced = False
        self.auto = None                      # 清單檔設定 auto_start 時：等讀到系統設定後自動開始排程
        self.pw_same = False                  # 清單檔設定 password_same_as_id：密碼＝帳號（檔案不含密碼）
        self.after(400, self._auto_load)
        self.after(600, self._read_system)

    # ================================================================ UI ====
    def _apply_theme(self):
        """商業軟體風格：淺色底、白色卡片、藍色主按鈕、紅色停止鈕、表格斑馬紋。"""
        import tkinter.font as tkfont
        st = ttk.Style(self)
        try:
            st.theme_use("clam")
        except Exception:
            pass
        fam = next((f for f in ("Microsoft JhengHei UI", "Microsoft JhengHei", "PingFang TC", "Noto Sans CJK TC",
                                "Noto Sans TC") if f in tkfont.families()), None)
        for name in ("TkDefaultFont", "TkTextFont", "TkHeadingFont", "TkMenuFont"):
            try:
                f = tkfont.nametofont(name)
                f.configure(size=10, **({"family": fam} if fam else {}))
            except Exception:
                pass
        C = self.C = {"bg": "#f4f6fb", "card": "#ffffff", "line": "#dfe4ee", "text": "#1f2937", "muted": "#6b7280",
                      "primary": "#2563eb", "primary_dk": "#1d4ed8", "ok": "#15803d", "bad": "#b91c1c",
                      "warn": "#b45309", "header": "#0f172a"}
        self.configure(background=C["bg"])
        st.configure(".", background=C["bg"], foreground=C["text"])
        st.configure("TFrame", background=C["card"])
        st.configure("TLabel", background=C["card"])
        st.configure("TRadiobutton", background=C["card"])
        st.configure("TCheckbutton", background=C["card"])
        st.configure("TLabelframe", background=C["card"], bordercolor=C["line"], relief="solid", borderwidth=1)
        st.configure("TLabelframe.Label", background=C["card"], foreground=C["primary_dk"],
                     font=(fam or "", 10, "bold"))
        for w in ("TLabelframe",):
            st.configure(w, padding=6)
        st.configure("Card.TLabel", background=C["card"])
        st.configure("TButton", padding=(10, 5))
        st.configure("Accent.TButton", background=C["primary"], foreground="white", bordercolor=C["primary"],
                     font=(fam or "", 10, "bold"))
        st.map("Accent.TButton", background=[("disabled", "#93b4f5"), ("active", C["primary_dk"])])
        st.configure("Danger.TButton", background="#fee2e2", foreground=C["bad"], bordercolor="#fecaca")
        st.map("Danger.TButton", background=[("active", "#fecaca")])
        st.configure("Treeview", rowheight=24, background=C["card"], fieldbackground=C["card"], bordercolor=C["line"])
        st.configure("Treeview.Heading", background="#eef2f9", foreground=C["text"], font=(fam or "", 10, "bold"),
                     relief="flat")
        st.map("Treeview", background=[("selected", "#dbe7ff")], foreground=[("selected", C["text"])])
        st.configure("Header.TFrame", background=C["header"])
        st.configure("Header.TLabel", background=C["header"], foreground="white", font=(fam or "", 15, "bold"))
        st.configure("HeaderSub.TLabel", background=C["header"], foreground="#9fb3d1")
        st.configure("Seg.TRadiobutton", background="#1e293b", foreground="#cbd5e1", padding=(12, 5),
                     indicatoron=False)
        st.map("Seg.TRadiobutton", background=[("selected", C["primary"]), ("active", "#334155")],
               foreground=[("selected", "white")])

    def _build_header(self):
        h = ttk.Frame(self, style="Header.TFrame", padding=(14, 8))
        h.pack(fill="x", side="top")
        ttk.Label(h, text=APP_NAME, style="Header.TLabel").pack(side="left")
        ttk.Label(h, text=f"  {APP_VERSION}　多帳號・準時送出・送後查證", style="HeaderSub.TLabel").pack(side="left")
        seg = ttk.Frame(h, style="Header.TFrame")
        seg.pack(side="right")
        ttk.Label(seg, text="送出方式", style="HeaderSub.TLabel").pack(side="left", padx=(0, 6))
        for val, txt in (("browser", "🌐 瀏覽器模式"), ("direct", "⚡ 直接連線模式")):
            ttk.Radiobutton(seg, text=txt, value=val, variable=self.mode, style="Seg.TRadiobutton",
                            command=self._on_mode).pack(side="left", padx=1)
        self.mode_tip = ttk.Label(h, style="HeaderSub.TLabel")
        self.mode_tip.pack(side="right", padx=12)
        self._on_mode(save=False)

    def _on_mode(self, save=True):
        tip = {"browser": "開 Edge 從系統網頁送出，可看到系統畫面",
               "direct": "不開瀏覽器，直接送出相同請求，準備最快"}[self.mode.get()]
        self.mode_tip.config(text=tip)
        if save:
            self._save()
            self.log(f"送出方式：{'瀏覽器模式' if self.mode.get() == 'browser' else '直接連線模式'}")

    def _build(self):
        P = {"padx": 6, "pady": 4}
        self._build_header()
        # 工具列：主要操作按鈕固定在最上方，任何螢幕大小都看得到
        self.toolbar = ttk.Frame(self, padding=(10, 6))
        self.toolbar.pack(fill="x", side="top")
        left = ttk.Frame(self)
        left.pack(side="left", fill="y", **P)
        mid = ttk.Frame(self)
        mid.pack(side="left", fill="both", expand=True, **P)

        # ① 月曆
        cal = ttk.LabelFrame(left, text="① 點選日期（可多選）")
        cal.pack(fill="x", **P)
        top = ttk.Frame(cal)
        top.pack(fill="x")
        ttk.Button(top, text="◀", width=3, command=lambda: self._shift_month(-1)).pack(side="left")
        self.month_lbl = ttk.Label(top, font=("", 12, "bold"), anchor="center")
        self.month_lbl.pack(side="left", expand=True, fill="x")
        ttk.Button(top, text="▶", width=3, command=lambda: self._shift_month(1)).pack(side="left")
        self.grid_frame = ttk.Frame(cal)
        self.grid_frame.pack(**P)
        qk = ttk.Frame(cal)
        qk.pack(fill="x")
        for txt, fn in [("全選", lambda d: True), ("週末", lambda d: d.weekday() >= 5),
                        ("平日", lambda d: d.weekday() < 5), ("清除", lambda d: False)]:
            ttk.Button(qk, text=txt, width=6, command=lambda fn=fn: self._quick(fn)).pack(side="left", padx=2)

        # ② 班
        pref = ttk.LabelFrame(left, text="② 選班（院區、班別、診1／診2）")
        pref.pack(fill="x", **P)
        for title, vs in (("院區", self.site_vars), ("班別", self.shift_vars)):
            r = ttk.Frame(pref)
            r.pack(fill="x", pady=2)
            ttk.Label(r, text=title, width=5).pack(side="left")
            for k, v in vs.items():
                ttk.Checkbutton(r, text=k, variable=v).pack(side="left", padx=3)
        r = ttk.Frame(pref)
        r.pack(fill="x", pady=2)
        ttk.Label(r, text="診別", width=5).pack(side="left")
        ttk.Combobox(r, textvariable=self.clinic_mode, values=list(CLINIC_MODES), state="readonly",
                     width=24).pack(side="left")
        ttk.Checkbutton(pref, text="備援放最後（同一天先試完各院區的診1、診2，最後才備援）",
                        variable=self.backup_last).pack(anchor="w", padx=4)

        # ③ 帳號（和系統一樣：選好班之後才輸入帳號密碼）
        acc = ttk.LabelFrame(left, text="③ 輸入帳號密碼（不會存檔）")
        acc.pack(fill="x", **P)
        ttk.Label(acc, text="員編 ID").grid(row=0, column=0, sticky="e", padx=4, pady=3)
        ttk.Entry(acc, textvariable=self.acc_id, width=18).grid(row=0, column=1, sticky="w", pady=3)
        ttk.Label(acc, text="密碼").grid(row=1, column=0, sticky="e", padx=4, pady=3)
        self.pw_entry = ttk.Entry(acc, textvariable=self.acc_pw, show="●", width=18)
        self.pw_entry.grid(row=1, column=1, sticky="w", pady=3)
        ttk.Checkbutton(acc, text="顯示", variable=self.acc_show,
                        command=lambda: self.pw_entry.config(show="" if self.acc_show.get() else "●")
                        ).grid(row=1, column=2, sticky="w", padx=4)
        ttk.Button(acc, text="➕ 加入清單（日期＋班＋這個帳號）", style="Accent.TButton",
                   command=self._add).grid(row=2, column=0, columnspan=3, sticky="we", padx=4, pady=(6, 2))

        # ④ 時間
        tm = ttk.LabelFrame(left, text="④ 開放時間（國家標準時間）")
        tm.pack(fill="x", **P)
        self.clock = ttk.Label(tm, font=("Consolas", 15, "bold"))
        self.clock.pack(anchor="w", padx=6)
        self.src_lbl = ttk.Label(tm, foreground="gray", wraplength=330)
        self.src_lbl.pack(anchor="w", padx=6)
        r = ttk.Frame(tm)
        r.pack(fill="x", **P)
        ttk.Entry(r, textvariable=self.open_time, width=20).pack(side="left")
        ttk.Button(r, text="重新校時", command=lambda: threading.Thread(target=self._sync, daemon=True).start()
                   ).pack(side="right")
        r2 = ttk.Frame(tm)
        r2.pack(fill="x", padx=6)
        self.sys_lbl = ttk.Label(r2, text="系統設定：讀取中…", foreground="#1f6f8b", wraplength=250, justify="left")
        self.sys_lbl.pack(side="left")
        ttk.Button(r2, text="從系統更新", command=self._read_system).pack(side="right")
        self.countdown = ttk.Label(tm, foreground="#c0392b", font=("", 11, "bold"))
        self.countdown.pack(anchor="w", padx=6, pady=(0, 4))

        # ③ 清單
        # 帳號總覽：每個帳號一列，看得到是否已列入排程；點一下只看他的班
        af = ttk.LabelFrame(mid, text="帳號總覽（點一個帳號，下方只顯示他的預約目標）")
        af.pack(fill="x", **P)
        acols = ("acct", "n", "days", "state")
        self.acct_tree = ttk.Treeview(af, columns=acols, show="headings", height=4, selectmode="browse")
        for c, t, w in zip(acols, ("帳號", "筆數", "日期（依送出順序）", "排程狀態"), (70, 45, 330, 200)):
            self.acct_tree.heading(c, text=t)
            self.acct_tree.column(c, width=w, anchor="center" if c in ("acct", "n") else "w", stretch=(c == "days"))
        self.acct_tree.pack(side="left", fill="x", expand=True)
        self.acct_tree.bind("<<TreeviewSelect>>", self._on_acct_select)
        ab = ttk.Frame(af)
        ab.pack(side="left", fill="y", padx=4)
        ttk.Button(ab, text="顯示全部", width=8, command=self._show_all).pack(pady=2)
        b_del_acct = ttk.Button(ab, text="刪除帳號", width=8, command=self._del_account)
        b_del_acct.pack(pady=2)

        pv = ttk.LabelFrame(mid, text="送出順序預覽（每天由左到右依序嘗試；同一帳號同一天已有預約會自動跳過）")
        pv.pack(fill="x", **P)
        self.preview = tk.Text(pv, height=6, wrap="none", font=("Consolas", 10))
        self.preview.tag_configure("acct", foreground="#1f6f8b", font=("Consolas", 10, "bold"))
        psb = ttk.Scrollbar(pv, command=self.preview.yview)
        self.preview.configure(yscrollcommand=psb.set)
        self.preview.pack(side="left", fill="x", expand=True)
        psb.pack(side="right", fill="y")

        # 願望清單 與 執行紀錄 放在同一組分頁，節省畫面空間（筆電 768 高度也放得下）
        self.nb = ttk.Notebook(mid)
        self.nb.pack(fill="both", expand=True, **P)
        lf = ttk.LabelFrame(self.nb, text="願望清單（每人每天只能 1 班：同一天多筆＝備選，依順序）")
        self.nb.add(lf, text="  願望清單  ")
        self.list_frame = lf
        cols = ("acct", "date", "wd", "site", "shift", "status")
        self.tree = ttk.Treeview(lf, columns=cols, show="headings", height=7, selectmode="extended")
        for c, t, w in zip(cols, ("帳號", "日期", "星期", "院區", "班別", "結果"), (60, 50, 35, 50, 140, 210)):
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, anchor="w" if c == "status" else "center", stretch=(c == "status"))
        sb = ttk.Scrollbar(lf, command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        bt = ttk.Frame(lf)
        bt.pack(side="right", fill="y", padx=4)
        sb.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<Delete>", lambda e: self._del())
        self.tree.tag_configure("odd", background="#f8fafd")
        self.tree.tag_configure("ok", foreground="#15803d")
        self.tree.tag_configure("bad", foreground="#b91c1c")
        self.tree.tag_configure("skip", foreground="#6b7280")
        self.tree.tag_configure("busy", foreground="#b45309")
        self.edit_btns = []
        for txt, fn in (("▲ 上移", lambda: self._move(-1)), ("▼ 下移", lambda: self._move(1)),
                        ("⇄ 診2先", self._swap), ("刪除", self._del), ("清空", self._clear),
                        ("載入清單檔", self._import), ("匯出雲端", self._export)):
            b = ttk.Button(bt, text=txt, width=8, command=fn)
            b.pack(pady=2)
            self.edit_btns.append(b)
        self.edit_btns.append(b_del_acct)
        self.count_lbl = ttk.Label(bt, foreground="gray")
        self.count_lbl.pack(pady=8)

        adv = ttk.LabelFrame(self.nb, text="進階設定")
        self.nb.add(adv, text="  進階設定  ")
        ttk.Label(adv, text="提前開網頁(秒)").grid(row=0, column=0, sticky="e", **P)
        ttk.Spinbox(adv, from_=5, to=300, width=5, textvariable=self.preload).grid(row=0, column=1, sticky="w")
        ttk.Label(adv, text="準時送出（不會提早）", foreground="gray").grid(row=0, column=2, columnspan=2, sticky="w", **P)
        ttk.Label(adv, text="未開放持續重試(秒)").grid(row=0, column=4, sticky="e", **P)
        ttk.Spinbox(adv, from_=10, to=600, width=5, textvariable=self.retry_sec).grid(row=0, column=5, sticky="w")
        ttk.Checkbutton(adv, text="保存原始碼與網路請求（密碼會遮蔽）", variable=self.capture
                        ).grid(row=1, column=0, columnspan=3, sticky="w", **P)
        ttk.Checkbutton(adv, text="照清單順序送出（取消＝日期由後往前）", variable=self.keep_order
                        ).grid(row=1, column=3, columnspan=3, sticky="w", **P)
        ttk.Checkbutton(adv, text="一次一班，完成後再送下一天（取消＝同一帳號各天同時送出）", variable=self.sequential
                        ).grid(row=3, column=0, columnspan=6, sticky="w", **P)
        ttk.Label(adv, text="網址").grid(row=2, column=0, sticky="e", **P)
        ttk.Entry(adv, textvariable=self.url).grid(row=2, column=1, columnspan=5, sticky="we", **P)
        adv.columnconfigure(5, weight=1)

        btns = self.toolbar
        self.btn_sched = ttk.Button(btns, text="⏰ 開始排程（時間到立即開始）", style="Accent.TButton",
                                    command=lambda: self._start(True))
        self.btn_now = ttk.Button(btns, text="▶ 立即執行", command=lambda: self._start(False))
        self.btn_test = ttk.Button(btns, text="🧪 測試（不送出）", command=self._test)
        self.btn_cap = ttk.Button(btns, text="🔍 手動操作並錄下原始碼", command=self._capture_only)
        self.btn_stop = ttk.Button(btns, text="■ 停止", style="Danger.TButton", command=self._stop, state="disabled")
        for b in (self.btn_sched, self.btn_now, self.btn_test, self.btn_cap, self.btn_stop):
            b.pack(side="left", padx=3)

        logf = ttk.LabelFrame(self.nb, text="執行紀錄（同時存到 logs 資料夾）")
        self.nb.add(logf, text="  執行紀錄  ")
        self.log_txt = tk.Text(logf, height=12, wrap="word", font=("Consolas", 10))
        sb2 = ttk.Scrollbar(logf, command=self.log_txt.yview)
        self.log_txt.configure(yscrollcommand=sb2.set)
        self.log_txt.pack(side="left", fill="both", expand=True)
        sb2.pack(side="right", fill="y")

    # ----------------------------------------------------------- 月曆 ----
    def _draw_calendar(self):
        for w in self.grid_frame.winfo_children():
            w.destroy()
        y, m = self.year.get(), self.month.get()
        self.month_lbl.config(text=f"{y}（民國 {y-1911}）年 {m} 月")
        for i, w in enumerate(WEEK):
            ttk.Label(self.grid_frame, text=w, width=4, anchor="center",
                      foreground="#c0392b" if i >= 5 else "").grid(row=0, column=i)
        listed = {w["date"] for w in self.wishes}
        self.day_vars = {}
        for r, week in enumerate(calendar.Calendar().monthdatescalendar(y, m), start=1):
            for c, d in enumerate(week):
                if d.month != m:
                    continue
                v = tk.BooleanVar(value=d in self.picked)
                self.day_vars[d] = v
                ok = self.sys_dates is None or not self.sys_dates or d in self.sys_dates
                tk.Checkbutton(self.grid_frame, text=str(d.day) + ("•" if d in listed else ""), variable=v,
                               indicatoron=False, width=3, selectcolor="#7fd3a0",
                               fg="#c0392b" if c >= 5 else "black",
                               bg="#d9f2e3" if (self.sys_dates and d in self.sys_dates) else None,
                               state="normal" if ok else "disabled",
                               command=lambda d=d, v=v: self._toggle(d, v)).grid(row=r, column=c, padx=1, pady=0)

    def _ensure_url(self):
        """網址不寫在程式裡：第一次使用時請使用者輸入，只存在這台電腦的設定檔。"""
        if self.url.get().strip():
            return True
        u = simpledialog.askstring("系統網址", "請貼上預班系統的網址：", parent=self)
        if u and u.strip().startswith("http"):
            self.url.set(u.strip())
            self._save()
            return True
        self.sys_lbl.config(text="尚未設定系統網址（在「進階 → 網址」輸入後按「從系統更新」）")
        return False

    def _read_system(self):
        """從系統讀取開放規則、下次開放時間與可排日期（背景執行，唯讀）。"""
        if not self._ensure_url():
            return
        self.sys_lbl.config(text="系統設定：讀取中…")
        url = self.url.get().strip()

        def work():
            try:
                info = check_settings.fetch(url)
            except Exception as e:
                info = {"err": str(e)}
            self.q.put(("sys", info))
        threading.Thread(target=work, daemon=True).start()

    def _apply_system(self, info):
        if info.get("err"):
            self.sys_lbl.config(text=f"系統設定讀取失敗：{info['err'][:60]}")
            self.log(f"讀取系統設定失敗：{info['err']}")
            if self.auto == "wait" and self.wishes:
                self._auto_go("改用清單上的開放時間")
            return
        self.sys_info = info
        old = self.open_time.get().strip()
        new = info["next_open"] + ":00"
        self.open_time.set(new)
        y, m = map(int, info["target_month"].split("-"))
        self.sys_dates = {dt.date.fromisoformat(d) for d in info.get("target_dates", [])}
        self.year.set(y)
        self.month.set(m)
        days = "、".join(f"{d.month}/{d.day}" for d in sorted(self.sys_dates)) or "系統尚未公布"
        self.sys_lbl.config(text=f"系統：{info['open_rule']}\n下次 {info['next_open']} 開放，預約 {m} 月\n可排：{days}")
        self.log(f"系統設定：{info['open_rule']}；下次開放 {info['next_open']}（預約 {info['target_month']}）；可排日期：{days}")
        if old and old != new:
            self.log(f"⚠ 開放時間已依系統更新：{old} → {new}")
        self._draw_calendar()
        if self.auto == "wait" and self.wishes:
            self._auto_go()

    def _auto_go(self, why=""):
        if self.auto != "wait":
            return
        if not self.synced:                   # 一定要先對好標準時間才排程，避免提早送出
            return self.after(1000, lambda: self._auto_go(why))
        if self._busy():                      # 測試或錄製還在進行：等它結束再自動開始
            return self.after(1000, lambda: self._auto_go(why))
        self.auto = "done"
        if why:
            self.log(why)
        self.log(f"▶ 自動開始排程（開放時間 {self.open_time.get().strip()}）")
        self._start(True, auto=True)

    def _toggle(self, d, v):
        (self.picked.add if v.get() else self.picked.discard)(d)

    def _quick(self, fn):
        for d, v in self.day_vars.items():
            v.set(fn(d))
            self._toggle(d, v)

    def _shift_month(self, k):
        y, m = self.year.get(), self.month.get() + k
        y, m = (y - 1, 12) if m < 1 else (y + 1, 1) if m > 12 else (y, m)
        self.year.set(y)
        self.month.set(m)
        self._draw_calendar()

    # ----------------------------------------------------------- 清單 ----
    def _add(self):
        uid, pw = self.acc_id.get().strip(), self.acc_pw.get()
        if not uid or not pw:
            return messagebox.showwarning("提醒", "選好日期和班之後，請在「③ 輸入帳號密碼」填員編和密碼，再按「加入清單」")
        if pw != pw.strip() and not messagebox.askyesno("提醒", "密碼前後有空白，確定嗎？"):
            return
        sites = [k for k, v in self.site_vars.items() if v.get()]
        shifts = [k for k, v in self.shift_vars.items() if v.get()]
        if not self.picked:
            return messagebox.showwarning("提醒", "請先在月曆點選日期")
        if not sites or not shifts:
            return messagebox.showwarning("提醒", "院區、班別至少各勾一個")
        self.creds[uid] = pw
        have = {(w["uid"], w["date"], w["site"], w["shift"], tuple(self._clinics(w))) for w in self.wishes}
        n = 0
        for d in sorted(self.picked):
            for s in sites:
                for h in shifts:
                    m = CLINIC_MODES[self.clinic_mode.get()]
                    if m == "ODDEVEN":
                        m = ["診1", "診2", "備援"] if d.day % 2 else ["診2", "診1", "備援"]
                    if (uid, d, s, h, tuple(m)) not in have:
                        self.wishes.append({"uid": uid, "date": d, "site": s, "shift": h, "order": DEFAULT_ORDER,
                                            "clinics": list(m),
                                            "bl": self.backup_last.get()})
                        n += 1
        self.picked.clear()
        self._draw_calendar()
        self._refresh_list()
        self._save()
        self.log(f"{uid}：加入 {n} 筆（目前帳號：{'、'.join(self._accounts())}）")

    def _refresh_list(self):
        self.tree.delete(*self.tree.get_children())
        for i, w in enumerate(self.wishes):
            if self.filter_uid and w["uid"] != self.filter_uid:
                continue
            d = w["date"]
            shift = w["shift"] + "｜" + "→".join(self._clinics(w)) + ("（備援最後）" if w.get("bl") else "")
            self.tree.insert("", "end", iid=str(i), values=(w["uid"], f"{d.month}/{d.day}", WEEK[d.weekday()], w["site"],
                                                            shift, w.get("status", "")),
                             tags=(self._status_tag(w.get("status", "")), "odd" if i % 2 else "even"))
        self.list_frame.config(text=("願望清單：只顯示 " + self.filter_uid + "（按「顯示全部」看所有帳號）")
                               if self.filter_uid else "願望清單（全部帳號；每人每天只能 1 班，同一天多筆＝備選）")
        self.count_lbl.config(text=f"共 {len(self.wishes)} 筆\n{len(self._accounts())} 個帳號")
        self._refresh_accounts()

    def _refresh_accounts(self):
        if hasattr(self, "preview"):
            self._refresh_preview()
        sel = self.filter_uid
        self.acct_tree.delete(*self.acct_tree.get_children())
        for uid in self._accounts():
            rows = [w for w in self.wishes if w["uid"] == uid]
            days = []
            for w in rows:
                t = f"{w['date'].month}/{w['date'].day}"
                if t not in days:
                    days.append(t)
            ok = sum(1 for w in rows if str(w.get("status", "")).startswith("✓"))
            state = self.acct_state.get(uid, "未排程")
            if ok:
                state += f"｜成功 {ok} 筆"
            self.acct_tree.insert("", "end", iid="acct_" + uid, values=(uid, len(rows), " → ".join(days), state))
        if sel and self.acct_tree.exists("acct_" + sel):
            self.acct_tree.selection_set("acct_" + sel)

    @staticmethod
    def _clinics(w):
        return w.get("clinics") or CLINIC_ORDERS[w["order"]]

    def _refresh_preview(self):
        """右側預覽：選取的帳號每天依序會試哪些格子（和實際送出完全相同）。"""
        self.preview.config(state="normal")
        self.preview.delete("1.0", "end")
        uids = [self.filter_uid] if self.filter_uid else self._accounts()
        for uid in uids:
            rows = [(i, w) for i, w in enumerate(self.wishes) if w["uid"] == uid]
            if not rows:
                continue
            wishes, _ = self._expand(rows)
            plan = reg_fast.build_plan(wishes, self.keep_order.get())
            self.preview.insert("end", f"【{uid}】{self.acct_state.get(uid, '未排程')}\n", "acct")
            for d in plan:
                seq = " → ".join(f"{c['location']}{c['shift'][0]}{c['clinic']}" for c in d["cands"])
                self.preview.insert("end", f"  {d['date'][5:].replace('-', '/')}：{seq}\n")
        if not uids:
            self.preview.insert("end", "（① 點日期 → ② 選班 → ③ 輸入帳號密碼 → 加入清單）")
        self.preview.config(state="disabled")

    def _on_acct_select(self, _e=None):
        s = self.acct_tree.selection()
        uid = s[0][5:] if s else None
        if uid != self.filter_uid:
            self.filter_uid = uid
            self._refresh_list()
            if uid:   # 帶出帳號，方便再幫他加班
                self.acc_id.set(uid)
                self.acc_pw.set(self.creds.get(uid, ""))

    def _show_all(self):
        self.filter_uid = None
        self.acct_tree.selection_remove(*self.acct_tree.selection())
        self._refresh_list()

    def _del_account(self):
        uid = self.filter_uid
        if not uid:
            return messagebox.showinfo("提示", "先在「帳號總覽」點選要刪除的帳號")
        if not messagebox.askyesno("刪除帳號", f"刪除 {uid} 和他的全部預約目標？"):
            return
        self.wishes = [w for w in self.wishes if w["uid"] != uid]
        self.creds.pop(uid, None)
        self.acct_state.pop(uid, None)
        self.filter_uid = None
        self._refresh_list()
        self._draw_calendar()

    @staticmethod
    def _status_tag(st):
        st = str(st)
        return "ok" if st.startswith("✓") else "bad" if st.startswith("✗") else \
            "skip" if st.startswith("-") or st.startswith("（") else "busy" if st else "none"

    def _accounts(self):
        """清單中出現的帳號（依第一次出現的順序）。"""
        seen = []
        for w in self.wishes:
            if w["uid"] not in seen:
                seen.append(w["uid"])
        return seen

    def _forget_unused(self):
        for u in list(self.creds):
            if u not in self._accounts():
                del self.creds[u]

    def _sel(self):
        return sorted(int(i) for i in self.tree.selection())

    def _move(self, k):
        sel = self._sel()
        if not sel:
            return
        idx = sel if k < 0 else sel[::-1]
        for i in idx:
            j = i + k
            if 0 <= j < len(self.wishes) and str(j) not in self.tree.selection():
                self.wishes[i], self.wishes[j] = self.wishes[j], self.wishes[i]
        new = [i + k for i in sel if 0 <= i + k < len(self.wishes)]
        self._refresh_list()
        self.tree.selection_set([str(i) for i in new])
        self._save()

    def _swap(self):
        sel = self._sel()
        if not sel:
            return messagebox.showinfo("提示", "先選取清單中的列（可多選），再按「⇄ 診2先」切換")
        for i in sel:
            w = self.wishes[i]
            cl = self._clinics(w)
            w["clinics"] = ["診2" if c == "診1" else "診1" if c == "診2" else c for c in cl]
        self._refresh_list()
        self.tree.selection_set([str(i) for i in sel])
        self._save()

    def _import(self):
        """載入清單檔（多帳號；不含密碼）。載入後可在畫面上逐一核對，密碼在開始時逐一輸入。"""
        path = filedialog.askopenfilename(title="選擇清單檔", filetypes=[("清單檔", "*.json"), ("全部", "*.*")])
        if path:
            self._import_path(path)

    def _find_list(self):
        """找自動載入的清單檔：拖到 exe 上的檔案 → exe 旁的 自動登記清單.json → exe 旁任何含 accounts 的 json。"""
        import sys
        for a in sys.argv[1:]:
            if a.lower().endswith(".json") and Path(a).is_file():
                return Path(a)
        fixed = HERE / "自動登記清單.json"
        if fixed.is_file():
            return fixed
        for f in sorted(HERE.glob("*.json")):
            if f == SAVE:
                continue
            try:
                if "accounts" in json.loads(f.read_text(encoding="utf-8")):
                    return f
            except Exception:
                pass
        return None

    def _auto_load(self):
        path = self._find_list()
        if not path:
            return
        self.log(f"找到清單檔：{path.name}，自動載入")
        self._import_path(path, ask=False)

    def _import_path(self, path, ask=True):
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            new = []
            for uid, rows in data["accounts"].items():
                for w in rows:
                    new.append({"uid": uid, "date": dt.date.fromisoformat(w["date"]), "site": w["site"],
                                "shift": w["shift"], "order": DEFAULT_ORDER, "clinics": list(w["clinics"]),
                                "bl": False})
        except Exception as e:
            return messagebox.showerror("載入失敗", f"檔案格式不正確：{e}")
        if ask and self.wishes and not messagebox.askyesno("載入清單", f"要用這個檔案取代目前清單（{len(self.wishes)} 筆）嗎？"):
            return
        self.wishes = new
        self.creds.clear()
        self.acct_state.clear()
        self.filter_uid = None
        self.keep_order.set(bool(data.get("keep_order", True)))
        if str(data.get("url", "")).startswith("http"):
            self.url.set(data["url"].strip())
        if data.get("mode") in ("browser", "direct"):
            self.mode.set(data["mode"])
            self._on_mode(save=False)
        if data.get("open_time"):
            self.open_time.set(str(data["open_time"]).strip())
        if "sequential" in data:
            self.sequential.set(bool(data["sequential"]))
        self.pw_same = bool(data.get("password_same_as_id"))
        self.auto = "wait" if data.get("auto_start") else None
        self._save()
        if new:
            first = min(w["date"] for w in new)
            self.year.set(first.year)
            self.month.set(first.month)
        self._draw_calendar()
        self._refresh_list()
        self.log(f"已載入 {Path(path).name}：{len(self._accounts())} 個帳號、{len(new)} 筆" +
                 ("（密碼＝帳號）" if self.pw_same else "（不含密碼，開始時逐一輸入）"))
        if self.auto:
            self.log("清單設定「自動啟動」：讀到系統開放時間後自動開始排程（讀不到就用清單上的時間）")
            self._read_system()
            self.after(45000, lambda: self._auto_go("系統設定 45 秒內沒讀到，改用清單上的開放時間"))

    def _export(self):
        """匯出給雲端執行的清單（不含帳號密碼）。"""
        if not self.wishes:
            return messagebox.showwarning("提醒", "清單是空的")
        data = {"url": self.url.get().strip(), "open_time": self.open_time.get().strip(),
                "wishes": [{"account": w["uid"], "date": w["date"].isoformat(), "site": w["site"], "shift": w["shift"],
                            "clinics": self._clinics(w)} for w in self.wishes]}
        out = HERE / "wishes.json"
        out.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        messagebox.showinfo("已匯出", f"已存成 {out}\n（不含帳號密碼）\n把內容貼給 Claude 即可在雲端執行。")

    def _del(self):
        sel = set(self._sel())
        self.wishes = [w for i, w in enumerate(self.wishes) if i not in sel]
        self._forget_unused()
        self._refresh_list()
        self._draw_calendar()
        self._save()

    def _clear(self):
        if self.wishes and messagebox.askyesno("清空", "確定清空整個清單？"):
            self.wishes = []
            self.creds.clear()
            self.acct_state.clear()
            self.filter_uid = None
            self._refresh_list()
            self._draw_calendar()
            self._save()

    # ----------------------------------------------------------- 時間 ----
    def _sync(self):
        self.offset, self.offset_src = core.sync_time(self.log)
        self.synced = True

    def _tick(self):
        now = dt.datetime.fromtimestamp(time.time() + self.offset)
        self.clock.config(text=now.strftime("%Y-%m-%d %H:%M:%S.") + str(now.microsecond // 100000))
        self.src_lbl.config(text="來源：" + self.offset_src)
        try:
            t = dt.datetime.strptime(self.open_time.get().strip(), "%Y-%m-%d %H:%M:%S")
            left = (t - now).total_seconds()
            if left > 0:
                h, r = divmod(int(left), 3600)
                self.countdown.config(text=f"距離開放 {h:02d}:{r//60:02d}:{r%60:02d}")
            else:
                self.countdown.config(text="已過開放時間")
        except ValueError:
            self.countdown.config(text="格式：2026-12-14 09:00:00")
        while not self.q.empty():
            kind, *a = self.q.get()
            if kind == "log":
                self.log_txt.insert("end", a[0] + "\n")
                self.log_txt.see("end")
            elif kind == "sys":
                self._apply_system(a[0])
            elif kind == "status":
                i, text = a
                if 0 <= i < len(self.wishes):
                    self.wishes[i]["status"] = text
                    if self.tree.exists(str(i)):
                        self.tree.set(str(i), "status", text)
                        self.tree.item(str(i), tags=(self._status_tag(text), "odd" if i % 2 else "even"))
                    self._refresh_accounts()
        if self.workers and not any(t.is_alive() for t in self.workers):
            self.workers = []
            for u in list(self.acct_state):
                if not self.acct_state[u].startswith("已結束"):
                    self.acct_state[u] = "已結束"
            if self.wishes and any(w.get("status") for w in self.wishes):
                self._write_summary()
            self._refresh_accounts()
            self._running(False)
        self.after(100, self._tick)

    def log(self, msg):
        t = dt.datetime.fromtimestamp(time.time() + self.offset).strftime("%H:%M:%S.%f")[:-3]
        line = f"[{t}] {msg}"
        self.q.put(("log", line))
        # 同時寫進 logs/ 的紀錄檔，之後可拿來改進程式（不含密碼）
        try:
            if not getattr(self, "log_path", None):
                d = HERE / "logs"
                d.mkdir(exist_ok=True)
                self.log_path = d / (dt.datetime.now().strftime("%Y%m%d_%H%M%S") + "_執行紀錄.log")
            with open(self.log_path, "a", encoding="utf-8") as fp:
                fp.write(dt.datetime.now().strftime("%Y-%m-%d ") + line + "\n")
        except Exception:
            pass

    def _write_summary(self):
        """執行結束後存一份結果總表（CSV，Excel 可開）。"""
        try:
            import csv
            d = HERE / "logs"
            d.mkdir(exist_ok=True)
            f = d / (dt.datetime.now().strftime("%Y%m%d_%H%M%S") + "_結果總表.csv")
            with open(f, "w", encoding="utf-8-sig", newline="") as fp:
                wr = csv.writer(fp)
                wr.writerow(["帳號", "日期", "院區", "班別", "診別順序", "結果"])
                for w in self.wishes:
                    wr.writerow([w["uid"], w["date"].isoformat(), w["site"], w["shift"],
                                 "→".join(self._clinics(w)), w.get("status", "")])
            self.log(f"結果總表已存：logs/{f.name}")
        except Exception as e:
            self.log(f"（結果總表存檔失敗：{e}）")

    # ----------------------------------------------------------- 執行 ----
    def _expand(self, rows):
        """把一個帳號的列轉成送出用的清單；勾「備援放最後」的日期，先排所有診1/診2，最後才排備援。
        回傳 (wishes, 對應到清單列的索引)。"""
        by_date, order = {}, []
        for gi, w in rows:
            if w["date"] not in by_date:
                by_date[w["date"]] = []
                order.append(w["date"])
            by_date[w["date"]].append((gi, w))
        out, idx = [], []
        for d in order:
            items = by_date[d]
            last = any(w.get("bl") for _, w in items)
            tail = []
            for gi, w in items:
                cl = self._clinics(w)
                main = [c for c in cl if c != "備援"] if last else cl
                if main:
                    out.append({"date": d, "site": w["site"], "shift": w["shift"], "clinics": main})
                    idx.append(gi)
                if last and "備援" in cl:
                    tail.append(({"date": d, "site": w["site"], "shift": w["shift"], "clinics": ["備援"]}, gi))
            for t, gi in tail:
                out.append(t)
                idx.append(gi)
        return out, idx

    def _per_account(self, dry_run=False):
        """依帳號分組：[(uid, 密碼, [(全域索引, wish)])]。缺密碼時跳出視窗補輸入。"""
        groups = []
        for uid in self._accounts():
            pw = self.creds.get(uid, "") or (uid if self.pw_same else "")
            if not pw and not dry_run:
                c = CredDialog(self, uid).result
                if not c or c[0] != uid:
                    messagebox.showwarning("提醒", f"{uid} 沒有密碼，已略過")
                    continue
                pw = self.creds[uid] = c[1]
            rows = [(i, w) for i, w in enumerate(self.wishes) if w["uid"] == uid]
            groups.append((uid, pw, rows))
        return groups

    def _busy(self):
        return any(t.is_alive() for t in self.workers)

    def _start(self, scheduled, auto=False):
        if self._busy():                      # 同一份清單只能執行一次，避免每個帳號開兩份互相搶
            return self.log("已經在執行中，這次啟動略過（不重複執行）")
        if not self._ensure_url():
            return messagebox.showwarning("提醒", "請先輸入系統網址")
        if not self.wishes:
            return messagebox.showwarning("提醒", "清單是空的，請先輸入帳號再加入要登記的班")
        open_ts = None
        if scheduled:
            try:
                open_ts = dt.datetime.strptime(self.open_time.get().strip(), "%Y-%m-%d %H:%M:%S").timestamp()
            except ValueError:
                return messagebox.showwarning("提醒", "開放時間格式應為 2026-12-15 09:00:00")
            if open_ts < time.time() + self.offset:
                if not auto and not messagebox.askyesno("提醒", "開放時間已過，要立即執行嗎？"):
                    return
                open_ts = None
        self.auto = "done"                    # 手動開始後，清單的「自動啟動」不再觸發第二次
        groups = self._per_account()
        if not groups or self._busy():
            return
        for w in self.wishes:
            w["status"] = "等待中"
        self._refresh_list()
        self._save()
        self.stop = threading.Event()
        for uid, pw, rows in groups:
            wishes, idx = self._expand(rows)
            opts = {
                "url": self.url.get().strip(), "user_id": uid, "password": pw,
                "wishes": wishes, "keep_order": self.keep_order.get(), "sequential": self.sequential.get(),
                "open_ts": open_ts, "offset": self.offset, "preload_sec": self.preload.get(),
                "retry_sec": self.retry_sec.get(), "capture": self.capture.get(), "headless": False,
            }
            self.log(f"{uid}：{len(rows)} 筆（密碼 {len(pw)} 個字，不顯示、不存檔）")
            self.acct_state[uid] = (f"✅ 已排程：{self.open_time.get().strip()[5:16]} 送出" if open_ts else "▶ 立即執行中")
            self._launch_one(uid, opts, idx)
        self._refresh_accounts()
        self.log(f"共 {len(groups)} 個帳號、{len(self.wishes)} 筆；" +
                 ("排程中，請勿關閉視窗、勿讓電腦睡眠" if open_ts else "立即執行"))

    def _test(self):
        """測試：每個帳號各載入系統、檢查 ID 與清單，不送出任何預約。"""
        if not self._ensure_url():
            return messagebox.showwarning("提醒", "請先輸入系統網址")
        if not self.wishes:
            return messagebox.showwarning("提醒", "清單是空的，請先輸入帳號再加入要登記的班")
        self.stop = threading.Event()
        self.log("開始測試（不會送出預約）")
        for uid, _, rows in self._per_account(dry_run=True):
            self.acct_state[uid] = "🧪 測試中（不送出）"
            wishes, idx = self._expand(rows)
            opts = {"url": self.url.get().strip(), "user_id": uid, "password": "",
                    "wishes": wishes, "keep_order": self.keep_order.get(), "sequential": self.sequential.get(),
                    "dry_run": True, "capture": self.capture.get(), "headless": False, "keep_open": True}
            self._launch_one(uid, opts, idx)
        self._refresh_accounts()

    def _capture_only(self):
        if not self._ensure_url():
            return
        self.stop = threading.Event()
        self.log("開啟網頁，請手動操作一輪（點日期、點班、輸入帳密）；結束按『停止』")
        booker = core.Booker({"url": self.url.get().strip(), "user_id": "", "password": ""}, self.log, self.stop)
        self._start_thread(lambda: booker.run_capture_only())

    def _launch_one(self, uid, opts, index_map):
        """一個帳號一個瀏覽器；狀態回寫到清單中對應的列。"""
        log = lambda m, u=uid: self.log(f"[{u}] {m}")
        on_status = lambda i, t, m=index_map: self.q.put(("status", m[i], t)) if 0 <= i < len(m) else None
        cls = reg_direct.DirectBooker if self.mode.get() == "direct" else reg_fast.FastBooker
        booker = cls(opts, log, self.stop, on_status=on_status)
        self._start_thread(lambda: booker.run())

    def _start_thread(self, fn):
        t = threading.Thread(target=lambda: self._safe(fn), daemon=True)
        self.workers.append(t)
        t.start()
        self._running(True)

    def _safe(self, fn):
        try:
            fn()
        except Exception as e:
            self.log(f"錯誤：{e}")

    def _stop(self):
        self.stop.set()
        self.log("停止中…")

    def _running(self, on):
        st = "disabled" if on else "normal"
        for b in [self.btn_sched, self.btn_now, self.btn_test, self.btn_cap] + self.edit_btns:
            b.config(state=st)
        self.btn_stop.config(state="normal" if on else "disabled")

    # ----------------------------------------------------------- 設定 ----
    def _save(self):
        data = {"url": self.url.get(), "open_time": self.open_time.get(),
                "preload": self.preload.get(), "advance": self.advance.get(),
                "retry_sec": self.retry_sec.get(), "capture": self.capture.get(), "mode": self.mode.get(),
                "sequential": self.sequential.get()}
        try:
            SAVE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _load(self):
        try:
            d = json.loads(SAVE.read_text(encoding="utf-8"))
        except Exception:
            return
        self.url.set(d.get("url") or core.DEFAULT_URL)
        self.open_time.set(d.get("open_time") or self.open_time.get())
        for k, var in (("preload", self.preload), ("advance", self.advance),
                       ("retry_sec", self.retry_sec), ("capture", self.capture), ("mode", self.mode),
                       ("sequential", self.sequential)):
            if k in d:
                var.set(d[k])


def selftest():
    """打包後的自我測試：有 REG_URL 就讀取系統設定（唯讀）；沒有就只測試能否開啟瀏覽器。結果寫到 selftest.txt。"""
    import os
    if os.environ.get("REG_URL"):
        info = check_settings.fetch()
    else:
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as p:
                b = core.launch_browser(p, True)
                pg = b.new_page()
                pg.set_content("<p>ok</p>")
                info = {"browser": "ok", "text": pg.inner_text("p")}
                b.close()
        except Exception as e:
            info = {"err": str(e)}
    (HERE / "selftest.txt").write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(info, ensure_ascii=False))
    return 1 if info.get("err") else 0


if __name__ == "__main__":
    import sys
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    App().mainloop()
