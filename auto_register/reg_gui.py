#!/usr/bin/env python3
"""
預班自動登記 — 圖形介面（多帳號）

「志願面板」：一個帳號的所有日期 × 院區 × 班別 × 診別全部攤開，點格子就編上順序，再點一次取消。
「全部帳號總表」左邊可一次套用到多個帳號：① 點日期（可多選）→ ② 依志願順序點班（按鈕上的數字就是順序）→ ③ 勾帳號（可多選）→ 套用。
右邊總表：每列一個帳號、每欄一天；點格子可以載回左邊修改。多人搶同一格首選時會標成橘色。
所有帳號由同一個程式同時執行；每個帳號一次送一班，完成後才送下一天。
清單自動存在 自動登記清單.json；密碼不存檔（只記「密碼＝帳號」這個選項）。
"""
import calendar
import copy
import datetime as dt
import json
import queue
import re
import shutil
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
SAVE = HERE / "gui_settings.json"     # 時間與模式設定
LIST_NAME = "自動登記清單.json"          # 帳號與願望清單（不含密碼）
WEEK = "一二三四五六日"
APP_NAME = "預班自動登記 Pro"
APP_VERSION = "v3.1"
CLINICS = ["診1", "診2", "備援"]
SHIFTS = list(core.SHIFTS)
SWAP = {"診1": "診2", "診2": "診1"}
OPEN_WINDOW = 2 * 3600                # 開放時段長度：超過就不自動補送


def short(slot):
    """(院區, 班別, 診別) → 林森白1"""
    site, shift, clinic = slot
    return f"{site}{shift[0]}{clinic.replace('診', '')}"


def modal(win, master):
    win.transient(master)
    win.resizable(False, False)
    win.update_idletasks()
    win.geometry(f"+{master.winfo_rootx() + 120}+{master.winfo_rooty() + 90}")
    win.grab_set()
    win.wait_window()


class AccountDialog(tk.Toplevel):
    """新增或修改一個帳號。"""

    def __init__(self, master, acct=None, pw=""):
        super().__init__(master, background="#ffffff")
        self.title("修改帳號" if acct else "新增帳號")
        self.result = None
        a = acct or {"uid": "", "name": "", "note": "", "enabled": True, "pw_same": True}
        self.v = {k: tk.StringVar(value=a[k]) for k in ("uid", "name", "note")}
        self.pw, self.same = tk.StringVar(value=pw), tk.BooleanVar(value=a["pw_same"])
        self.enabled, self.show = tk.BooleanVar(value=a["enabled"]), tk.BooleanVar()
        f = ttk.Frame(self, padding=16)
        f.pack()
        for i, (k, t) in enumerate((("uid", "員編 ID"), ("name", "姓名（選填）"), ("note", "備註（選填）"))):
            ttk.Label(f, text=t).grid(row=i, column=0, sticky="e", padx=6, pady=4)
            e = ttk.Entry(f, textvariable=self.v[k], width=26, state="disabled" if acct and k == "uid" else "normal")
            e.grid(row=i, column=1, columnspan=2, sticky="w", pady=4)
            if i == (1 if acct else 0):
                e.focus_set()
        ttk.Label(f, text="密碼").grid(row=3, column=0, sticky="e", padx=6, pady=4)
        ttk.Checkbutton(f, text="密碼和帳號相同", variable=self.same, command=self._upd).grid(row=3, column=1, sticky="w")
        self.e_pw = ttk.Entry(f, textvariable=self.pw, show="●", width=26)
        self.e_pw.grid(row=4, column=1, sticky="w")
        ttk.Checkbutton(f, text="顯示", variable=self.show, command=self._upd).grid(row=4, column=2, padx=4)
        ttk.Label(f, text="密碼只在這次有效，不會存檔；下次開始前會再詢問", foreground="#6b7280"
                  ).grid(row=5, column=1, columnspan=2, sticky="w")
        ttk.Checkbutton(f, text="啟用（取消＝保留資料但不登記）", variable=self.enabled
                        ).grid(row=6, column=1, columnspan=2, sticky="w", pady=(8, 0))
        b = ttk.Frame(f)
        b.grid(row=7, column=0, columnspan=3, pady=(12, 0))
        ttk.Button(b, text="確定", style="Accent.TButton", command=self._ok).pack(side="left", padx=4)
        ttk.Button(b, text="取消", command=self.destroy).pack(side="left", padx=4)
        self.bind("<Return>", lambda e: self._ok())
        self._upd()
        modal(self, master)

    def _upd(self):
        self.e_pw.config(state="disabled" if self.same.get() else "normal", show="" if self.show.get() else "●")

    def _ok(self):
        uid = self.v["uid"].get().strip().upper()
        if not uid:
            return messagebox.showwarning("提醒", "請輸入員編 ID", parent=self)
        self.result = ({"uid": uid, "name": self.v["name"].get().strip(), "note": self.v["note"].get().strip(),
                        "enabled": self.enabled.get(), "pw_same": self.same.get()},
                       "" if self.same.get() else self.pw.get())
        self.destroy()


class BulkDialog(tk.Toplevel):
    """一次貼上很多帳號：每行一個「員編 姓名 備註」。"""

    def __init__(self, master):
        super().__init__(master, background="#ffffff")
        self.title("批次新增帳號")
        self.result = None
        self.same = tk.BooleanVar(value=True)
        f = ttk.Frame(self, padding=16)
        f.pack()
        ttk.Label(f, text="每行一個帳號：員編　姓名　備註（用空白、逗號或 Tab 分開；姓名和備註可省略）").pack(anchor="w")
        self.t = tk.Text(f, width=52, height=12)
        self.t.pack(pady=6)
        self.t.focus_set()
        ttk.Checkbutton(f, text="這些帳號的密碼都和帳號相同（取消＝開始前再輸入）", variable=self.same).pack(anchor="w")
        b = ttk.Frame(f)
        b.pack(pady=(10, 0))
        ttk.Button(b, text="新增", style="Accent.TButton", command=self._ok).pack(side="left", padx=4)
        ttk.Button(b, text="取消", command=self.destroy).pack(side="left", padx=4)
        modal(self, master)

    def _ok(self):
        out = []
        for line in self.t.get("1.0", "end").splitlines():
            c = [x for x in re.split(r"[\s,，、]+", line.strip()) if x]
            if c:
                out.append({"uid": c[0].upper(), "name": c[1] if len(c) > 1 else "", "note": " ".join(c[2:]),
                            "enabled": True, "pw_same": self.same.get()})
        self.result = out
        self.destroy()


class PasswordDialog(tk.Toplevel):
    """開始前一次填完所有還沒有密碼的帳號。留空的帳號這次不執行。"""

    def __init__(self, master, accts):
        super().__init__(master, background="#ffffff")
        self.title("輸入密碼（只在這次有效，不會存檔）")
        self.result = None
        show = tk.BooleanVar()
        f = ttk.Frame(self, padding=16)
        f.pack()
        ttk.Label(f, text="以下帳號需要密碼；留空的帳號這次不會執行").grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 6))
        self.vars, ents = {}, []
        for i, a in enumerate(accts, 1):
            v = self.vars[a["uid"]] = tk.StringVar()
            ttk.Label(f, text=f"{a['uid']} {a['name']}").grid(row=i, column=0, sticky="e", padx=6, pady=3)
            e = ttk.Entry(f, textvariable=v, show="●", width=24)
            e.grid(row=i, column=1, pady=3)
            ents.append(e)
        ents[0].focus_set()
        n = len(accts) + 1
        ttk.Checkbutton(f, text="顯示密碼（檢查用）", variable=show,
                        command=lambda: [e.config(show="" if show.get() else "●") for e in ents]
                        ).grid(row=n, column=1, sticky="w")
        b = ttk.Frame(f)
        b.grid(row=n + 1, column=0, columnspan=2, pady=(10, 0))
        ttk.Button(b, text="確定", style="Accent.TButton", command=self._ok).pack(side="left", padx=4)
        ttk.Button(b, text="取消", command=self.destroy).pack(side="left", padx=4)
        self.bind("<Return>", lambda e: self._ok())
        modal(self, master)

    def _ok(self):
        self.result = {u: v.get() for u, v in self.vars.items() if v.get()}
        self.destroy()


class PickDialog(tk.Toplevel):
    """勾選多個帳號。"""

    def __init__(self, master, text, accts):
        super().__init__(master, background="#ffffff")
        self.title("選擇帳號")
        self.result = None
        f = ttk.Frame(self, padding=16)
        f.pack()
        ttk.Label(f, text=text).grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 6))
        self.v = {}
        for i, a in enumerate(accts):
            self.v[a["uid"]] = tk.BooleanVar()
            ttk.Checkbutton(f, text=f"{a['uid']} {a['name']}", variable=self.v[a["uid"]]
                            ).grid(row=1 + i // 4, column=i % 4, sticky="w", padx=6, pady=2)
        b = ttk.Frame(f)
        b.grid(row=99, column=0, columnspan=4, pady=(10, 0))
        ttk.Button(b, text="複製", style="Accent.TButton", command=self._ok).pack(side="left", padx=4)
        ttk.Button(b, text="取消", command=self.destroy).pack(side="left", padx=4)
        modal(self, master)

    def _ok(self):
        self.result = [u for u, v in self.v.items() if v.get()]
        self.destroy()


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"{APP_NAME} {APP_VERSION}")
        self.geometry("1280x800")
        self.minsize(1100, 690)
        try:
            self.state("zoomed")              # Windows：直接最大化，總表看得到最多帳號
        except tk.TclError:
            pass
        self.q = queue.Queue()
        self.offset, self.offset_src = 0.0, "本機時間（尚未校時）"
        self.synced = False
        self.workers = []                     # 每個帳號一個執行緒
        self.stop = threading.Event()

        self.accts = []                       # [{uid, name, note, enabled, pw_same}]
        self.wishes = []                      # [{uid, date, site, shift, clinics, status}]，順序＝送出順序
        self.creds = {}                       # 員編 -> 密碼，只在記憶體
        self.acct_state = {}                  # 員編 -> 排程狀態
        self.undo = []                        # 復原用的 (accts, wishes)
        self.checked = set()                  # ③ 勾選的帳號
        self.cur = None                       # 總表選取的帳號
        self.slots = []                       # ② 目前點的班，依志願順序 [(院區, 班別, 診別)]
        self.picked = set()                   # ① 目前點的日期

        nxt = (dt.date.today().replace(day=1) + dt.timedelta(days=32)).replace(day=1)
        prev = nxt - dt.timedelta(days=1)
        self.year, self.month = tk.IntVar(value=nxt.year), tk.IntVar(value=nxt.month)
        self.sys_dates = None                 # 系統公布的可排日期（None＝尚未讀取）
        self.sys_info = None
        self.swap_even = tk.BooleanVar(value=False)
        self.keep_order = tk.BooleanVar(value=True)
        self.sequential = tk.BooleanVar(value=True)
        self.auto_start = tk.BooleanVar(value=False)
        self.url = tk.StringVar(value=core.DEFAULT_URL)
        self.open_time = tk.StringVar(value=f"{prev.year}-{prev.month:02d}-15 09:00:00")
        self.preload = tk.IntVar(value=40)
        self.retry_sec = tk.IntVar(value=90)
        self.capture = tk.BooleanVar(value=True)
        self.mode = tk.StringVar(value="direct")
        self.auto = None                      # "wait"＝等讀到系統開放時間後自動開始排程
        self.can_save = True                  # 清單檔讀取失敗時不覆寫
        self._bak = False
        self._dirty = True

        self._load()
        self._apply_theme()
        self._build()
        self._redraw()
        self.after(100, self._tick)
        self.after(300, lambda: threading.Thread(target=self._sync, daemon=True).start())
        self.after(400, self._auto_load)
        self.after(600, self._read_system)
        self.protocol("WM_DELETE_WINDOW", self._close)

    def _close(self):
        if not self._busy() or messagebox.askyesno("關閉程式", "正在排程或執行中，關閉後就不會登記。確定要關閉嗎？"):
            self.stop.set()
            self._save()
            self.destroy()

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
        P = {"padx": 6, "pady": 3}
        self._build_header()
        tb = ttk.Frame(self, padding=(10, 6))
        tb.pack(fill="x")
        self.btn_sched = ttk.Button(tb, text="⏰ 全部帳號開始排程", style="Accent.TButton", command=lambda: self._start(True))
        self.btn_now = ttk.Button(tb, text="▶ 立即執行", command=lambda: self._start(False))
        self.btn_test = ttk.Button(tb, text="測試（不送出）", command=self._test)
        self.btn_stop = ttk.Button(tb, text="■ 停止", style="Danger.TButton", command=self._stop, state="disabled")
        for b in (self.btn_sched, self.btn_now, self.btn_test, self.btn_stop):
            b.pack(side="left", padx=3)
        self.countdown = ttk.Label(tb, foreground="#c0392b", font=("", 13, "bold"))
        self.countdown.pack(side="left", padx=14)
        self.edit_btns = []
        for t, fn in (("匯出清單", self._export), ("載入清單", self._import), ("↶ 復原", self._undo)):
            b = ttk.Button(tb, text=t, command=fn)
            b.pack(side="right", padx=3)
            self.edit_btns.append(b)

        self.views = ttk.Notebook(self)
        self.views.pack(fill="both", expand=True, padx=4, pady=(0, 4))
        pv, body = ttk.Frame(self.views), ttk.Frame(self.views)
        self.views.add(pv, text="  ✎ 志願面板（一個帳號）  ")
        self.views.add(body, text="  ▦ 全部帳號總表與執行狀況  ")
        self._build_panel(pv)
        left = ttk.Frame(body)
        left.pack(side="left", fill="y", padx=(6, 0))
        mid = ttk.Frame(body)
        mid.pack(side="left", fill="both", expand=True)

        # ① 日期
        cal = ttk.LabelFrame(left, text="① 點日期（可多選）")
        cal.pack(fill="x", **P)
        top = ttk.Frame(cal)
        top.pack(fill="x")
        ttk.Button(top, text="◀", width=3, command=lambda: self._shift_month(-1)).pack(side="left")
        self.month_lbl = ttk.Label(top, font=("", 11, "bold"), anchor="center")
        self.month_lbl.pack(side="left", expand=True, fill="x")
        ttk.Button(top, text="▶", width=3, command=lambda: self._shift_month(1)).pack(side="left")
        self.cal_grid = ttk.Frame(cal)
        self.cal_grid.pack(pady=2)

        # ② 班：點的先後就是志願順序
        pf = ttk.LabelFrame(left, text="② 依志願順序點班（數字＝順序）")
        pf.pack(fill="x", **P)
        g = ttk.Frame(pf)
        g.pack()
        self.slot_btns = {}
        for j, sh in enumerate(SHIFTS):
            ttk.Label(g, text=sh, anchor="center", foreground=self.C["muted"]).grid(row=0, column=1 + j * 4, columnspan=3)
            ttk.Label(g, text="", width=1).grid(row=0, column=4 + j * 4)
        for i, site in enumerate(core.SITES, 1):
            ttk.Label(g, text=site).grid(row=i, column=0, padx=(2, 5))
            for j, sh in enumerate(SHIFTS):
                for k, cl in enumerate(CLINICS):
                    key = (site, sh, cl)
                    b = tk.Button(g, width=5, relief="flat", bd=0, highlightthickness=1, padx=0, pady=2,
                                  command=lambda key=key: self._toggle_slot(key))
                    b.grid(row=i, column=1 + j * 4 + k, padx=1, pady=1)
                    self.slot_btns[key] = b
        self.slot_lbl = ttk.Label(pf, foreground=self.C["primary_dk"], wraplength=370, justify="left")
        self.slot_lbl.pack(anchor="w", padx=4, pady=(3, 0))
        r = ttk.Frame(pf)
        r.pack(fill="x")
        ttk.Checkbutton(r, text="偶數日把診1、診2對調", variable=self.swap_even).pack(side="left")
        ttk.Button(r, text="清除重點", command=self._clear_slots).pack(side="right")

        # ③ 帳號
        af = ttk.LabelFrame(left, text="③ 勾選帳號（可多選）")
        af.pack(fill="both", expand=True, **P)
        r = ttk.Frame(af)
        r.pack(fill="x", side="bottom")
        b1 = ttk.Button(r, text="✔ 套用到勾選的帳號", style="Accent.TButton", command=self._apply)
        b1.pack(side="left", fill="x", expand=True, pady=(4, 0))
        b2 = ttk.Button(r, text="移除這些日期", command=self._remove)
        b2.pack(side="left", padx=(4, 0), pady=(4, 0))
        r = ttk.Frame(af)
        r.pack(fill="x", side="bottom")
        self.edit_btns += [b1, b2]
        for t, fn in (("＋新增", self._acct_add), ("批次新增", self._acct_bulk), ("修改", self._acct_edit),
                      ("刪除", self._acct_del), ("全選", self._acct_all)):
            b = ttk.Button(r, text=t, width=len(t) + 3 if len(t) > 2 else 5, command=fn, padding=(2, 3))
            b.pack(side="left", padx=1, pady=(3, 0), expand=True, fill="x")
            self.edit_btns.append(b)
        cols = ("on", "uid", "name", "pw")
        w = ttk.Frame(af)
        w.pack(fill="both", expand=True)
        self.acct_tree = ttk.Treeview(w, columns=cols, show="headings", height=4, selectmode="browse")
        for c, t, wd in zip(cols, ("", "帳號", "姓名／備註", "密碼"), (30, 80, 160, 80)):
            self.acct_tree.heading(c, text=t)
            self.acct_tree.column(c, width=wd, anchor="w" if c == "name" else "center", stretch=(c == "name"))
        sb = ttk.Scrollbar(w, command=self.acct_tree.yview)
        self.acct_tree.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.acct_tree.pack(side="left", fill="both", expand=True)
        self.acct_tree.tag_configure("off", foreground="#9ca3af")
        self.acct_tree.bind("<ButtonRelease-1>", self._acct_click)
        self.acct_tree.bind("<Double-1>", lambda e: self._acct_edit())

        # 時間
        tm = ttk.LabelFrame(mid, text="開放時間（國家標準時間）")
        tm.pack(fill="x", **P)
        self.clock = ttk.Label(tm, font=("Consolas", 14, "bold"))
        self.clock.grid(row=0, column=0, sticky="w", padx=6)
        ttk.Label(tm, text="開放").grid(row=0, column=2, sticky="e")
        ttk.Entry(tm, textvariable=self.open_time, width=20).grid(row=0, column=3, padx=4)
        ttk.Button(tm, text="從系統更新", command=self._read_system).grid(row=0, column=4, padx=2)
        ttk.Button(tm, text="重新校時", command=lambda: threading.Thread(target=self._sync, daemon=True).start()
                   ).grid(row=0, column=5, padx=2)
        self.sys_lbl = ttk.Label(tm, text="系統設定：讀取中…", foreground="#1f6f8b", justify="left")
        self.sys_lbl.grid(row=1, column=0, columnspan=6, sticky="w", padx=6)
        self.src_lbl = ttk.Label(tm, foreground="gray")
        self.src_lbl.grid(row=2, column=0, columnspan=4, sticky="w", padx=6)
        ttk.Checkbutton(tm, text="開啟程式後自動排程", variable=self.auto_start, command=self._save_list
                        ).grid(row=2, column=4, columnspan=2, sticky="e")
        tm.columnconfigure(1, weight=1)

        # 總表
        mf = ttk.LabelFrame(mid, text="全部帳號總表（點格子可載回左邊修改）")
        mf.pack(fill="both", expand=True, **P)
        self.warn_lbl = ttk.Label(mf, foreground=self.C["warn"], wraplength=820, justify="left")
        self.warn_lbl.pack(side="bottom", anchor="w", padx=4)
        w = ttk.Frame(mf)
        w.pack(fill="both", expand=True)
        self.cv = tk.Canvas(w, background=self.C["card"], highlightthickness=0, height=300)
        ys, xs = ttk.Scrollbar(w, command=self.cv.yview), ttk.Scrollbar(w, orient="horizontal", command=self.cv.xview)
        self.cv.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        ys.pack(side="right", fill="y")
        xs.pack(side="bottom", fill="x")
        self.cv.pack(fill="both", expand=True)
        self.cv.bind("<Button-1>", self._cv_click)
        self.cv.bind("<Configure>", lambda e: setattr(self, "_dirty", True))
        for ev, k in (("<MouseWheel>", None), ("<Button-4>", -1), ("<Button-5>", 1)):
            self.cv.bind(ev, lambda e, k=k: self.cv.yview_scroll(k or (-1 if e.delta > 0 else 1), "units"))

        # 分頁
        self.nb = ttk.Notebook(mid)
        self.nb.pack(fill="both", expand=True, **P)
        of = ttk.Frame(self.nb, padding=4)
        self.nb.add(of, text="  送出順序與結果  ")
        bt = ttk.Frame(of)
        bt.pack(side="right", fill="y", padx=4)
        for t, k in (("▲ 提前", -1), ("▼ 延後", 1)):
            b = ttk.Button(bt, text=t, width=8, command=lambda k=k: self._move_day(k))
            b.pack(pady=2)
            self.edit_btns.append(b)
        self.day_lbl = ttk.Label(of, foreground=self.C["primary_dk"])
        self.day_lbl.pack(anchor="w")
        cols = ("n", "date", "seq", "res")
        self.day_tree = ttk.Treeview(of, columns=cols, show="headings", height=4, selectmode="browse")
        for c, t, wd in zip(cols, ("順序", "日期", "當天志願（由左到右依序嘗試）", "結果"), (45, 75, 400, 230)):
            self.day_tree.heading(c, text=t)
            self.day_tree.column(c, width=wd, anchor="w" if c in ("seq", "res") else "center", stretch=(c == "seq"))
        self.day_tree.pack(fill="both", expand=True)
        for t, c in (("ok", "#15803d"), ("bad", "#b91c1c"), ("skip", "#15803d"), ("busy", "#b45309")):
            self.day_tree.tag_configure(t, foreground=c)

        lf = ttk.Frame(self.nb, padding=4)
        self.nb.add(lf, text="  執行紀錄  ")
        self.log_txt = tk.Text(lf, height=8, wrap="word", font=("Consolas", 10))
        sb2 = ttk.Scrollbar(lf, command=self.log_txt.yview)
        self.log_txt.configure(yscrollcommand=sb2.set)
        sb2.pack(side="right", fill="y")
        self.log_txt.pack(side="left", fill="both", expand=True)

        adv = ttk.Frame(self.nb, padding=8)
        self.nb.add(adv, text="  進階設定  ")
        ttk.Label(adv, text="系統網址").grid(row=0, column=0, sticky="e", **P)
        ttk.Entry(adv, textvariable=self.url).grid(row=0, column=1, columnspan=4, sticky="we", **P)
        ttk.Label(adv, text="提前準備(秒)").grid(row=1, column=0, sticky="e", **P)
        ttk.Spinbox(adv, from_=5, to=300, width=5, textvariable=self.preload).grid(row=1, column=1, sticky="w")
        ttk.Label(adv, text="未開放持續重試(秒)").grid(row=1, column=2, sticky="e", **P)
        ttk.Spinbox(adv, from_=10, to=600, width=5, textvariable=self.retry_sec).grid(row=1, column=3, sticky="w")
        ttk.Checkbutton(adv, text="一次一班，完成後再送下一天（建議）", variable=self.sequential
                        ).grid(row=2, column=0, columnspan=3, sticky="w", **P)
        ttk.Checkbutton(adv, text="照清單順序送出（取消＝日期由後往前）", variable=self.keep_order
                        ).grid(row=2, column=3, columnspan=2, sticky="w", **P)
        ttk.Checkbutton(adv, text="瀏覽器模式：保存原始碼與網路請求（密碼會遮蔽）", variable=self.capture
                        ).grid(row=3, column=0, columnspan=3, sticky="w", **P)
        self.btn_cap = ttk.Button(adv, text="手動操作並錄下原始碼", command=self._capture_only)
        self.btn_cap.grid(row=3, column=3, sticky="w", **P)
        adv.columnconfigure(4, weight=1)

    # ------------------------------------------------------- 志願面板 ----
    PH, PR, PD, PO = 66, 40, 132, 74          # 標題高、列高、日期欄寬、送出順序欄寬

    def _build_panel(self, f):
        side = ttk.LabelFrame(f, text="帳號")
        side.pack(side="left", fill="y", padx=6, pady=4)
        self.p_list = ttk.Treeview(side, columns=("uid", "n"), show="headings", selectmode="browse", height=8)
        for c, t, w in (("uid", "帳號", 105), ("n", "天數", 42)):
            self.p_list.heading(c, text=t)
            self.p_list.column(c, width=w, anchor="w" if c == "uid" else "center")
        self.p_list.pack(fill="both", expand=True)
        self.p_list.bind("<<TreeviewSelect>>", self._p_select)
        for t, fn in (("＋新增帳號", self._acct_add), ("批次新增", self._acct_bulk), ("修改帳號", self._acct_edit)):
            b = ttk.Button(side, text=t, command=fn)
            b.pack(fill="x", pady=(3, 0))
            self.edit_btns.append(b)
        main = ttk.Frame(f)
        main.pack(side="left", fill="both", expand=True, padx=(0, 6), pady=4)
        top = ttk.Frame(main)
        top.pack(fill="x", pady=(2, 4))
        ttk.Button(top, text="◀", width=3, command=lambda: self._shift_month(-1)).pack(side="left")
        self.p_title = ttk.Label(top, font=("", 13, "bold"), foreground=self.C["primary_dk"])
        self.p_title.pack(side="left", padx=8)
        ttk.Button(top, text="▶", width=3, command=lambda: self._shift_month(1)).pack(side="left")
        for t, fn in (("清除這個月", self._p_clear), ("複製給其他帳號", self._p_copy_accts), ("這天套用到所有日期", self._p_copy_days)):
            b = ttk.Button(top, text=t, command=fn)
            b.pack(side="right", padx=(4, 0))
            self.edit_btns.append(b)
        self.p_tip = ttk.Label(main, foreground=self.C["text"], justify="left", wraplength=1020)
        self.p_tip.pack(side="bottom", anchor="w", pady=(4, 2))
        ttk.Label(main, foreground=self.C["muted"], text="點格子＝編上 1、2、3…（那一天的志願順序），再點一次取消。"
                  "右邊「送出順序」是日期的先後：先點的日期先送，用 ▲▼ 調整。橘色＝和其他帳號的首選相同，綠色＝已登記到。"
                  ).pack(side="bottom", anchor="w")
        w = ttk.Frame(main)
        w.pack(fill="both", expand=True)
        self.pc = tk.Canvas(w, background=self.C["card"], highlightthickness=1, highlightbackground=self.C["line"])
        ys, xs = ttk.Scrollbar(w, command=self.pc.yview), ttk.Scrollbar(w, orient="horizontal", command=self.pc.xview)
        self.pc.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        ys.pack(side="right", fill="y")
        xs.pack(side="bottom", fill="x")
        self.pc.pack(fill="both", expand=True)
        self.pc.bind("<Button-1>", self._p_click)
        self.pc.bind("<Configure>", lambda e: setattr(self, "_dirty", True))
        for ev, k in (("<MouseWheel>", None), ("<Button-4>", -1), ("<Button-5>", 1)):
            self.pc.bind(ev, lambda e, k=k: self.pc.yview_scroll(k or (-1 if e.delta > 0 else 1), "units"))
        self.p_day = None                     # 最後點的日期（複製用）
        self.pw = 36

    def _p_cols(self):
        return [(site, sh, cl) for site in core.SITES for sh in SHIFTS for cl in CLINICS]

    def _p_dates(self):
        """系統公布的可排日期；還沒公布時列出整個月。"""
        if any(self._in_month(d) for d in self.sys_dates or ()):
            return sorted({d for d in self.sys_dates if self._in_month(d)} | set(self._days(self.cur)))
        y, m = self.year.get(), self.month.get()
        return [dt.date(y, m, i + 1) for i in range(calendar.monthrange(y, m)[1])]

    def _draw_panel(self):
        c, C, a = self.pc, self.C, self._acct(self.cur)
        t = self.p_list
        t.delete(*t.get_children())
        for x in self.accts:
            t.insert("", "end", iid=x["uid"], values=(f"{x['uid']} {x['name']}", len(self._days(x["uid"]))))
        if a:
            t.selection_set(a["uid"])
            t.see(a["uid"])
        c.delete("all")
        self.p_title.config(text=f"{self.year.get()} 年 {self.month.get()} 月　" + (f"{a['uid']} {a['name']}" if a else "請先新增帳號"))
        if not a:
            c.create_text(30, 40, anchor="w", fill=C["muted"], font=("TkDefaultFont", 12), text="左邊按「＋新增帳號」就可以開始填志願。")
            self.p_tip.config(text="")
            return
        cols, dates, days = self._p_cols(), self._p_dates(), self._days(self.cur)
        self.pw = pw = max(33, min(60, (c.winfo_width() - self.PD - self.PO - 4) // len(cols)))
        f, fb, fn = ("TkDefaultFont", 9), ("TkDefaultFont", 10, "bold"), ("TkDefaultFont", 13, "bold")
        W = self.PD + pw * len(cols) + self.PO
        H = self.PH + self.PR * len(dates)
        c.create_rectangle(0, 0, W, self.PH, fill="#eef2f9", width=0)
        c.create_text(10, self.PH / 2, text="日期", anchor="w", font=fb)
        c.create_text(W - self.PO / 2, self.PH / 2, text="送出順序", font=fb)
        for i, site in enumerate(core.SITES):
            x = self.PD + i * 6 * pw
            c.create_text(x + 3 * pw, 12, text=site, font=("TkDefaultFont", 12, "bold"), fill=C["header"])
            for j, sh in enumerate(SHIFTS):
                x2 = x + j * 3 * pw
                c.create_rectangle(x2 + 1, 24, x2 + 3 * pw - 1, 43, fill="#fff7d6" if j == 0 else "#dfe4f5", width=0)
                c.create_text(x2 + 1.5 * pw, 33, text=sh, font=f)
                for k, cl in enumerate(CLINICS):
                    c.create_text(x2 + (k + .5) * pw, 55, text=cl, font=f, fill=C["muted"])
        conf = self._conflicts()
        for r, d in enumerate(dates):
            y, seq = self.PH + r * self.PR, self._day(self.cur, d)
            kind, txt = self._result(self.cur, d)
            got = txt.split()[-1] if kind in ("ok", "skip") else ""      # 實際登記到的那一格
            if d == self.p_day:
                c.create_rectangle(0, y, W, y + self.PR, fill="#dbe7ff", width=0)
            c.create_text(10, y + self.PR / 2, anchor="w", font=fb, text=f"{d.month}/{d.day}（{WEEK[d.weekday()]}）",
                          fill="#c0392b" if d.weekday() >= 5 else C["text"])
            if kind in ("ok", "skip", "bad", "busy"):
                c.create_text(self.PD - 6, y + self.PR / 2, anchor="e", font=fb,
                              text={"ok": "✓", "skip": "✓", "bad": "✗", "busy": "…"}[kind],
                              fill={"ok": C["ok"], "skip": C["ok"], "bad": C["bad"], "busy": C["warn"]}[kind])
            for i, key in enumerate(cols):
                x = self.PD + i * pw
                n = seq.index(key) + 1 if key in seq else 0
                clash = n == 1 and (d, key) in conf
                c.create_rectangle(x + 2, y + 4, x + pw - 2, y + self.PR - 4, outline="#cbd5e1",
                                   fill=C["ok"] if got == short(key) else "#ea580c" if clash else C["primary"] if n == 1 else "#60a5fa" if n
                                   else "#fffdf3" if key[1] == SHIFTS[0] else "#f3f5fc")
                if n or got == short(key):
                    c.create_text(x + pw / 2, y + self.PR / 2, text=str(n or "✓"), font=fn, fill="white")
            x = W - self.PO
            if d in days:
                c.create_text(x + 16, y + self.PR / 2, text=str(days.index(d) + 1), font=fn, fill=C["primary_dk"])
                c.create_text(x + 38, y + self.PR / 2, text="▲", font=f, fill=C["muted"])
                c.create_text(x + 60, y + self.PR / 2, text="▼", font=f, fill=C["muted"])
            c.create_line(0, y + self.PR, W, y + self.PR, fill=C["line"])
        for i in range(len(core.SITES) + 1):
            x = self.PD + i * 6 * pw
            c.create_line(x, 0, x, H, fill="#94a3b8")
        c.configure(scrollregion=(0, 0, W, H + 2))
        lines = [f"{i}. {d.month}/{d.day}：" + " → ".join(map(short, self._day(self.cur, d))) for i, d in enumerate(days, 1)]
        self.p_tip.config(text="登記順序　" + ("　｜　".join(lines) if lines else "（還沒有志願）"))

    def _p_select(self, _e=None):
        sel = self.p_list.selection()
        if sel and sel[0] != self.cur:
            self.cur, self.p_day = sel[0], None
            self._dirty = True

    def _p_click(self, e):
        x, y = self.pc.canvasx(e.x), self.pc.canvasy(e.y)
        dates, cols = self._p_dates(), self._p_cols()
        r = int((y - self.PH) // self.PR)
        if not self._acct(self.cur) or y < self.PH or r >= len(dates):
            return
        if self._locked():
            return messagebox.showinfo("提示", "執行中不能修改，請先按「停止」")
        d = self.p_day = dates[r]
        i, end = int((x - self.PD) // self.pw), self.PD + self.pw * len(cols)
        if self.PD <= x < end:
            seq, key = self._day(self.cur, d), cols[i]
            seq.remove(key) if key in seq else seq.append(key)
            self._checkpoint()
            self._set_day(self.cur, d, seq)
            self._save_list()
        elif x >= end + 27 and d in self._days(self.cur):
            self._shift_day(d, -1 if x < end + 49 else 1)
        self._draw_panel()
        self._dirty = True

    def _p_copy_days(self):
        seq = self._day(self.cur, self.p_day) if self.p_day else []
        if not seq:
            return messagebox.showinfo("提示", "先點一個已經填好志願的日期，再按這個按鈕")
        ds = self._p_dates() if self.sys_dates else [d for d in self._p_dates() if d in self._days(self.cur)]
        if messagebox.askyesno("套用到所有日期", f"把 {self.p_day.month}/{self.p_day.day} 的順序套用到這個月全部 {len(ds)} 天？\n"
                               "其他日期原本的志願會被取代（可按「復原」）"):
            self._checkpoint()
            for d in ds:
                self._set_day(self.cur, d, seq)
            self._changed()

    def _p_copy_accts(self):
        days = self._days(self.cur) if self._acct(self.cur) else []
        others = [a for a in self.accts if a["uid"] != self.cur]
        if not days or not others:
            return messagebox.showinfo("提示", "目前帳號要先有志願，而且要有其他帳號")
        to = PickDialog(self, f"把 {self.cur} 這個月的 {len(days)} 天複製給：", others).result
        if to:
            self._checkpoint()
            for u in to:
                for d in days:
                    self._set_day(u, d, self._day(self.cur, d))
            self._changed()

    def _p_clear(self):
        if self._acct(self.cur) and self._days(self.cur) and messagebox.askyesno("清除", f"清除 {self.cur} 這個月的全部志願？（可按「復原」）"):
            self._checkpoint()
            for d in self._days(self.cur):
                self._set_day(self.cur, d, [])
            self._changed()

    # ----------------------------------------------------------- 資料 ----
    def _set_day(self, uid, d, slots):
        """設定某帳號某天的志願；已有這一天就保留原本的送出順序，新的一天排在最後。"""
        at = next((i for i, w in enumerate(self.wishes) if w["uid"] == uid and w["date"] == d), len(self.wishes))
        self.wishes = [w for w in self.wishes if not (w["uid"] == uid and w["date"] == d)]
        self.wishes[at:at] = [{"uid": uid, "date": d, "site": s, "shift": h, "clinics": [c]} for s, h, c in slots]

    def _acct(self, uid):
        return next((a for a in self.accts if a["uid"] == uid), None)

    def _accounts(self):
        return [a["uid"] for a in self.accts]

    @staticmethod
    def _clinics(w):
        return w["clinics"]

    def _day(self, uid, d):
        """某帳號某天的志願，依順序 [(院區, 班別, 診別)]。"""
        return [(w["site"], w["shift"], c) for w in self.wishes if w["uid"] == uid and w["date"] == d
                for c in w["clinics"]]

    def _days(self, uid, all_months=False):
        """某帳號的日期，依送出順序；預設只看目前月份。"""
        out = []
        for w in self.wishes:
            if w["uid"] == uid and w["date"] not in out and (all_months or self._in_month(w["date"])):
                out.append(w["date"])
        return out

    def _in_month(self, d):
        return (d.year, d.month) == (self.year.get(), self.month.get())

    def _month_dates(self):
        ds = {w["date"] for w in self.wishes if self._in_month(w["date"])}
        return sorted(ds | {d for d in self.sys_dates or () if self._in_month(d)} | {d for d in self.picked if self._in_month(d)})

    def _sendable(self, d):
        """只送系統公布的可排日期；還沒讀到系統資料時，至少不送過去的日期。"""
        return d in self.sys_dates if self.sys_dates else d > dt.date.today()

    def _conflicts(self):
        """多個啟用帳號的首選是同一格 → {(日期, 格子): [帳號]}"""
        m = {}
        for a in self.accts:
            if a["enabled"]:
                for d in self._days(a["uid"]):
                    m.setdefault((d, self._day(a["uid"], d)[0]), []).append(a["uid"])
        return {k: v for k, v in m.items() if len(v) > 1}

    def _result(self, uid, d):
        """這一天目前的結果：(類別, 文字)。"""
        rows = [w for w in self.wishes if w["uid"] == uid and w["date"] == d]
        st = [str(w.get("status") or "") for w in rows]
        for w, t in zip(rows, st):
            if t.startswith("✓"):
                cl = next((c for c in w["clinics"] if c in t), w["clinics"][0])
                return "ok", "✓ " + short((w["site"], w["shift"], cl))
        for t in st:
            if t.startswith("-"):
                m = re.search(r"(" + "|".join(core.SITES) + r") (\S+班) (診\d|備援)", t)
                return "skip", "✓ 已有 " + (short(m.groups()) if m else "預約")
        if any("密碼錯誤" in t for t in st):
            return "bad", "✗ 密碼錯誤"
        live = [t for t in st if t and t != "等待中"]
        if live and self.acct_state.get(uid) == "已結束" and not any(t.startswith("測試") for t in live):
            return "bad", "✗ 沒有登記到"
        if live:
            return "busy", next((t for t in reversed(live) if "已被選走" not in t), live[-1])
        return ("wait", "等待中") if any(st) else ("", "")

    def _checkpoint(self):
        self.undo.append(copy.deepcopy((self.accts, self.wishes)))
        del self.undo[:-30]

    def _undo(self):
        if self.undo:
            self.accts, self.wishes = self.undo.pop()
            self._changed()

    def _changed(self):
        self.checked &= set(self._accounts())
        if self.cur not in self._accounts():
            self.cur = self.accts[0]["uid"] if self.accts else None
        self._save_list()
        self._redraw()

    # ----------------------------------------------------------- 繪圖 ----
    def _redraw(self):
        self._draw_calendar()
        self._draw_slots()
        self._draw_accts()
        self._draw_matrix()
        self._draw_days()
        self._draw_panel()

    def _draw_calendar(self):
        for w in self.cal_grid.winfo_children():
            w.destroy()
        y, m = self.year.get(), self.month.get()
        self.month_lbl.config(text=f"{y}（民國 {y - 1911}）年 {m} 月")
        for i, w in enumerate(WEEK):
            ttk.Label(self.cal_grid, text=w, anchor="center", foreground="#c0392b" if i >= 5 else ""
                      ).grid(row=0, column=i)
        for r, week in enumerate(calendar.Calendar().monthdatescalendar(y, m), start=1):
            for c, d in enumerate(week):
                if d.month != m:
                    continue
                ok = not self.sys_dates or d in self.sys_dates
                on = d in self.picked
                bg = self.C["primary"] if on else "#d9f2e3" if self.sys_dates and ok else "#f3f4f6"
                fg = "white" if on else "#c0392b" if c >= 5 else "#1f2937"
                tk.Button(self.cal_grid, text=str(d.day), width=4, relief="flat", bd=0, bg=bg, fg=fg, padx=0, pady=2,
                          activebackground="#93c5fd", disabledforeground="#c7ccd4",
                          state="normal" if ok or on else "disabled",
                          command=lambda d=d: self._toggle_date(d)).grid(row=r, column=c, padx=1, pady=1)

    def _draw_slots(self):
        for key, b in self.slot_btns.items():
            on = key in self.slots
            b.config(text=f"{self.slots.index(key) + 1}·{key[2]}" if on else key[2],
                     bg=self.C["primary"] if on else "#eef2f9", fg="white" if on else "#374151",
                     activebackground="#93c5fd", highlightbackground=self.C["line"])
        self.slot_lbl.config(text="順序：" + (" → ".join(map(short, self.slots)) or "（先點的就是第一志願）"))

    def _draw_accts(self):
        t = self.acct_tree
        t.delete(*t.get_children())
        for a in self.accts:
            u = a["uid"]
            pw = "同帳號" if a["pw_same"] else "已輸入" if self.creds.get(u) else "開始時問"
            t.insert("", "end", iid=u, tags=() if a["enabled"] else ("off",),
                     values=("☑" if u in self.checked else "☐", u,
                             " ".join(x for x in (a["name"], a["note"], "" if a["enabled"] else "（停用）") if x), pw))
        self.acct_tree.heading("name", text=f"姓名／備註（共 {len(self.accts)} 個）")

    HEAD, ROWH, COL0, COLW = 28, 40, 150, 78

    def _draw_matrix(self):
        self._dirty = False
        c, C = self.cv, self.C
        c.delete("all")
        dates, conf = self._month_dates(), self._conflicts()
        bad = {(u, k[0]) for k, us in conf.items() for u in us}
        f, fb = ("TkDefaultFont", 9), ("TkDefaultFont", 10, "bold")
        self.COLW = max(78, min(120, (c.winfo_width() - self.COL0) // max(1, len(dates))))      # 依視窗寬度調整
        W = self.COL0 + max(1, len(dates)) * self.COLW
        passed = self.countdown.cget("text") == "已過開放時間"
        c.create_rectangle(0, 0, W, self.HEAD, fill="#eef2f9", width=0)
        c.create_text(8, self.HEAD / 2, text="帳號", anchor="w", font=fb)
        for j, d in enumerate(dates):
            c.create_text(self.COL0 + (j + .5) * self.COLW, self.HEAD / 2, font=fb,
                          text=f"{d.month}/{d.day}（{WEEK[d.weekday()]}）", fill="#c0392b" if d.weekday() >= 5 else C["text"])
        col = {"ok": ("#dcfce7", "#15803d"), "skip": ("#dcfce7", "#15803d"), "bad": ("#fee2e2", "#b91c1c"),
               "busy": ("#fef9c3", "#92400e"), "wait": ("#e8f0ff", "#1d4ed8"), "": ("#e8f0ff", "#1d4ed8")}
        for i, a in enumerate(self.accts):
            u, y = a["uid"], self.HEAD + i * self.ROWH
            if u == self.cur:
                c.create_rectangle(0, y, W, y + self.ROWH, fill="#dbe7ff", width=0)
            tc = C["text"] if a["enabled"] else "#9ca3af"
            c.create_text(8, y + 13, text=f"{u} {a['name']}", anchor="w", font=fb, fill=tc)
            c.create_text(8, y + 28, anchor="w", font=f, fill=C["muted"],
                          text=("停用" if not a["enabled"] else ("執行中" if passed and self.acct_state.get(u) == "已排程" else self.acct_state.get(u, "未排程"))) + f"・{len(self._days(u))} 天")
            for j, d in enumerate(dates):
                x, seq = self.COL0 + j * self.COLW, self._day(u, d)
                kind, txt = self._result(u, d)
                bg, fg = col[kind]
                l1 = short(seq[0]) if seq else ""
                l2 = f"備選 {len(seq) - 1} 個" if len(seq) > 1 else ""
                if kind in ("ok", "skip", "bad"):
                    l1, l2 = txt.replace("✓ 已有 ", "✓ "), "原本已有" if kind == "skip" else ""
                elif kind == "busy":
                    l1, l2 = short(seq[0]), "測試 OK" if txt.startswith("測試OK") else "✗ 請看紀錄" if txt.startswith("✗") else "進行中…"
                if (u, d) in bad and kind in ("", "wait"):
                    bg, fg = "#ffedd5", "#c2410c"
                    l1 = "⚠ " + l1
                if not seq:
                    bg, fg, l1 = "#f9fafb", "#c7ccd4", "＋"
                elif not a["enabled"]:
                    bg, fg = "#f3f4f6", "#9ca3af"
                c.create_rectangle(x + 2, y + 3, x + self.COLW - 2, y + self.ROWH - 3, fill=bg, outline=C["line"])
                c.create_text(x + self.COLW / 2, y + (13 if l2 else self.ROWH / 2), text=l1, fill=fg, font=fb if seq else f)
                if l2:
                    c.create_text(x + self.COLW / 2, y + 28, text=l2, fill=fg, font=f)
            c.create_line(0, y + self.ROWH, W, y + self.ROWH, fill=C["line"])
        if not self.accts:
            c.create_text(20, 60, anchor="w", fill=C["muted"], font=("TkDefaultFont", 11),
                          text="還沒有帳號。請在左下角按「＋新增」或「批次新增」，或按右上角「載入清單」。")
        c.configure(scrollregion=(0, 0, W, self.HEAD + max(1, len(self.accts)) * self.ROWH + 4))
        txt = "；".join(f"{k[0].month}/{k[0].day} {short(k[1])}：{'、'.join(us)}" for k, us in sorted(conf.items())[:4])
        more = f"…等 {len(conf)} 組（總表橘色格子）" if len(conf) > 4 else ""
        self.warn_lbl.config(text=f"⚠ 首選相同，會互相搶：{txt}{more}" if txt else "")

    def _draw_days(self):
        t, sel = self.day_tree, self.day_tree.selection()
        t.delete(*t.get_children())
        a = self._acct(self.cur)
        self.day_lbl.config(text=f"{a['uid']} {a['name']}：由上到下，完成一天才送下一天" if a else "請先在總表點一個帳號")
        for i, d in enumerate(self._days(self.cur) if a else [], 1):
            kind, txt = self._result(self.cur, d)
            t.insert("", "end", iid=d.isoformat(), tags=(kind,),
                     values=(i, f"{d.month}/{d.day}（{WEEK[d.weekday()]}）", " → ".join(map(short, self._day(self.cur, d))), txt))
        for s in sel:
            if t.exists(s):
                t.selection_set(s)

    # ----------------------------------------------------------- 編輯 ----
    def _locked(self):
        return self._busy()

    def _toggle_date(self, d):
        self.picked ^= {d}
        self._draw_calendar()
        self._draw_matrix()

    def _shift_month(self, k):
        n = self.year.get() * 12 + self.month.get() - 1 + k
        self.year.set(n // 12)
        self.month.set(n % 12 + 1)
        self.picked.clear()
        self._redraw()

    def _toggle_slot(self, key):
        self.slots.remove(key) if key in self.slots else self.slots.append(key)
        self._draw_slots()

    def _clear_slots(self):
        self.slots = []
        self._draw_slots()

    def _cv_click(self, e):
        x, y = self.cv.canvasx(e.x), self.cv.canvasy(e.y)
        i, j = int((y - self.HEAD) // self.ROWH), int((x - self.COL0) // self.COLW)
        if y < self.HEAD or i >= len(self.accts):
            return
        self.cur = self.accts[i]["uid"]
        dates = self._month_dates()
        if x >= self.COL0 and j < len(dates):
            d = dates[j]
            self.picked, self.checked = {d}, {self.cur}
            seq = self._day(self.cur, d)
            if seq:                       # 空格子保留目前點好的班，方便直接套用
                self.slots = list(dict.fromkeys(seq))
                self.swap_even.set(False)
        self._redraw()

    def _target(self):
        if self._locked():
            messagebox.showinfo("提示", "執行中不能修改，請先按「停止」")
        elif not self.picked:
            messagebox.showwarning("提醒", "① 請先點日期")
        elif not self.checked:
            messagebox.showwarning("提醒", "③ 請勾選帳號；還沒有帳號請按「＋新增」")
        else:
            return True

    def _apply(self):
        """把點好的班套用到「勾選的帳號 × 選取的日期」；該日期原本的志願會被取代，日期的送出順序不變。"""
        if not self._target():
            return
        if not self.slots:
            return messagebox.showwarning("提醒", "② 請依志願順序點班")
        self._checkpoint()
        uids = [u for u in self._accounts() if u in self.checked]
        for u in uids:
            for d in sorted(self.picked):
                swap = self.swap_even.get() and d.day % 2 == 0
                self._set_day(u, d, [(s, h, SWAP.get(c, c) if swap else c) for s, h, c in self.slots])
        self.log(f"已套用：{'、'.join(uids)}｜{'、'.join(f'{d.month}/{d.day}' for d in sorted(self.picked))}｜"
                 + " → ".join(map(short, self.slots)))
        self.cur = uids[0]
        self.picked.clear()
        self._changed()

    def _remove(self):
        if self._target():
            self._checkpoint()
            self.wishes = [w for w in self.wishes if not (w["uid"] in self.checked and w["date"] in self.picked)]
            self.picked.clear()
            self._changed()

    def _move_day(self, k):
        sel = self.day_tree.selection()
        if sel and not self._locked() and self._shift_day(dt.date.fromisoformat(sel[0]), k):
            self._redraw()

    def _shift_day(self, d, k):
        """把目前帳號的某一天往前或往後移一位。"""
        days = self._days(self.cur)
        i = days.index(d)
        if not 0 <= i + k < len(days):
            return False
        self._checkpoint()
        days[i], days[i + k] = days[i + k], days[i]
        rest = [x for x in self._days(self.cur, True) if x not in days]
        mine = {x: [w for w in self.wishes if w["uid"] == self.cur and w["date"] == x] for x in days + rest}
        self.wishes = [w for w in self.wishes if w["uid"] != self.cur] + [w for x in rest + days for w in mine[x]]
        self._save_list()
        return True

    # ----------------------------------------------------------- 帳號 ----
    def _acct_click(self, e):
        u = self.acct_tree.identify_row(e.y)
        if not u:
            return
        if self.acct_tree.identify_column(e.x) == "#1":
            self.checked ^= {u}
        self.cur = u
        self._draw_accts()
        self.acct_tree.selection_set(u)
        self._draw_matrix()
        self._draw_days()

    def _acct_all(self):
        self.checked = set() if self.checked >= set(self._accounts()) else set(self._accounts())
        self._draw_accts()

    def _put_acct(self, a, pw=""):
        old = self._acct(a["uid"])
        if old:
            old.update(a)
        else:
            self.accts.append(a)
        self.creds.pop(a["uid"], None)
        if pw:
            self.creds[a["uid"]] = pw
        return not old

    def _acct_add(self):
        r = AccountDialog(self).result
        if not r:
            return
        if self._acct(r[0]["uid"]):
            return messagebox.showwarning("提醒", f"{r[0]['uid']} 已經在清單中，請用「修改」")
        self._checkpoint()
        self._put_acct(*r)
        self.cur = r[0]["uid"]
        self.checked = {self.cur}
        self._changed()

    def _acct_bulk(self):
        r = BulkDialog(self).result
        if not r:
            return
        self._checkpoint()
        new = [a["uid"] for a in r if not self._acct(a["uid"]) and self._put_acct(a)]
        self.checked = set(new)
        self.log(f"批次新增 {len(new)} 個帳號" + (f"；{len(r) - len(new)} 個重複，已略過" if len(r) > len(new) else ""))
        self._changed()

    def _acct_edit(self):
        a = self._acct(self.cur)
        if not a or self._locked():
            return
        r = AccountDialog(self, a, self.creds.get(self.cur, "")).result
        if r:
            self._checkpoint()
            self._put_acct(*r)
            self._changed()

    def _acct_del(self):
        us = [u for u in self._accounts() if u in self.checked] or ([self.cur] if self.cur else [])
        if not us or not messagebox.askyesno("刪除帳號", f"刪除 {'、'.join(us)} 和全部志願？（可按「復原」）"):
            return
        self._checkpoint()
        self.accts = [a for a in self.accts if a["uid"] not in us]
        self.wishes = [w for w in self.wishes if w["uid"] not in us]
        for u in us:
            self.creds.pop(u, None)
        self._changed()

    # ----------------------------------------------------------- 清單檔 ----
    def _dump(self, with_url):
        out = {"note": "帳號與願望清單（不含密碼）", "mode": self.mode.get(), "open_time": self.open_time.get().strip(),
               "auto_start": self.auto_start.get(), "sequential": self.sequential.get(), "keep_order": self.keep_order.get(),
               "profiles": {a["uid"]: {k: a[k] for k in ("name", "note", "enabled", "pw_same")} for a in self.accts},
               "accounts": {a["uid"]: [{"date": w["date"].isoformat(), "site": w["site"], "shift": w["shift"],
                                        "clinics": w["clinics"]} for w in self.wishes if w["uid"] == a["uid"]]
                            for a in self.accts}}
        if with_url:
            out["url"] = self.url.get().strip()
        return json.dumps(out, ensure_ascii=False, indent=1)

    def _save_list(self):
        """每次修改都自動存檔；第一次覆寫前先備份原檔。"""
        if not self.can_save:
            return
        f = HERE / LIST_NAME
        try:
            if f.exists() and not self._bak:
                shutil.copyfile(f, HERE / (LIST_NAME + ".bak"))
            self._bak = True
            tmp = HERE / (LIST_NAME + ".tmp")
            tmp.write_text(self._dump(True), encoding="utf-8")
            tmp.replace(f)
        except Exception as e:
            self.log(f"⚠ 清單存檔失敗：{e}")

    def _export(self):
        """匯出給雲端後援使用的清單（不含密碼、不含網址）。"""
        if not self.wishes:
            return messagebox.showwarning("提醒", "清單是空的")
        path = filedialog.asksaveasfilename(title="匯出清單", defaultextension=".json", filetypes=[("清單檔", "*.json")],
                                            initialfile=f"願望清單_{self.year.get()}-{self.month.get():02d}.json")
        if path:
            Path(path).write_text(self._dump(False), encoding="utf-8")
            messagebox.showinfo("已匯出", f"已存成 {path}\n（不含密碼和網址）\n把檔案傳給 Claude，雲端就能當後援。")

    def _import(self):
        path = filedialog.askopenfilename(title="選擇清單檔", filetypes=[("清單檔", "*.json"), ("全部", "*.*")])
        if path:
            self._import_path(path)

    def _find_list(self):
        """找自動載入的清單檔：拖到 exe 上的檔案 → exe 旁的 自動登記清單.json → exe 旁任何含 accounts 的 json。"""
        import sys
        for a in sys.argv[1:]:
            if a.lower().endswith(".json") and Path(a).is_file():
                return Path(a)
        fixed = HERE / LIST_NAME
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
        if path:
            self.log(f"找到清單檔：{path.name}，自動載入")
            self._import_path(path, ask=False)

    def _import_path(self, path, ask=True):
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            prof, accts, new = data.get("profiles", {}), [], []
            for uid, rows in data["accounts"].items():
                p = prof.get(uid, {})
                accts.append({"uid": uid, "name": str(p.get("name", "")), "note": str(p.get("note", "")),
                              "enabled": bool(p.get("enabled", True)),
                              "pw_same": bool(p.get("pw_same", data.get("password_same_as_id", False)))})
                for w in rows:
                    new.append({"uid": uid, "date": dt.date.fromisoformat(w["date"]), "site": w["site"],
                                "shift": w["shift"], "clinics": list(w["clinics"])})
        except Exception as e:
            if not ask:
                self.can_save = False     # 不要覆寫讀不懂的檔案
                self.log("⚠ 清單檔讀取失敗，這次的修改不會自動存檔")
            return messagebox.showerror("載入失敗", f"檔案格式不正確：{e}")
        merge = False
        if ask and self.accts:
            merge = messagebox.askyesnocancel("載入清單", "是＝合併（同一帳號同一天以新檔為準）\n否＝整份取代目前的清單")
            if merge is None:
                return
        self._checkpoint()
        if merge:
            over = {(w["uid"], w["date"]) for w in new}
            self.wishes = [w for w in self.wishes if (w["uid"], w["date"]) not in over] + new
            have = set(self._accounts())
            self.accts += [a for a in accts if a["uid"] not in have]
        else:
            self.accts, self.wishes = accts, new
            self.acct_state.clear()
            self.keep_order.set(bool(data.get("keep_order", True)))
            self.sequential.set(bool(data.get("sequential", True)))
            if data.get("mode") in ("browser", "direct"):
                self.mode.set(data["mode"])
                self._on_mode(save=False)
            if data.get("open_time") and not self.sys_info:
                self.open_time.set(str(data["open_time"]).strip())
        if str(data.get("url", "")).startswith("http"):
            self.url.set(data["url"].strip())
        if not ask:
            self.auto_start.set(bool(data.get("auto_start")))
            self.auto = "wait" if data.get("auto_start") else None
        if new and not self.sys_info:
            last = max(w["date"] for w in new)
            self.year.set(last.year)
            self.month.set(last.month)
        self.checked = set()
        self._save()
        self._changed()
        self.log(f"已載入 {Path(path).name}：{len(accts)} 個帳號")
        if self.auto == "wait":
            self.log("「開啟程式後自動排程」已打開：讀到系統開放時間後自動開始")
            self._read_system()
            self.after(45000, lambda: self._auto_go("系統設定 45 秒內沒讀到，改用清單上的開放時間"))

    # ----------------------------------------------------------- 系統 ----
    def _ensure_url(self):
        """網址不寫在程式裡：第一次使用時請使用者輸入，只存在這台電腦的設定檔。"""
        if self.url.get().strip():
            return True
        u = simpledialog.askstring("系統網址", "請貼上預班系統的網址：", parent=self)
        if u and u.strip().startswith("http"):
            self.url.set(u.strip())
            self._save()
            return True
        self.sys_lbl.config(text="尚未設定系統網址（在「進階設定 → 網址」輸入後按「從系統更新」）")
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
        self.sys_lbl.config(text=f"系統：{info['open_rule']}；下次 {info['next_open']} 開放，預約 {m} 月\n可排：{days}")
        self.log(f"系統設定：{info['open_rule']}；下次開放 {info['next_open']}（預約 {info['target_month']}）；可排日期：{days}")
        if old and old != new:
            self.log(f"⚠ 開放時間已依系統更新：{old} → {new}")
        self._redraw()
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

    # ----------------------------------------------------------- 時間 ----
    def _sync(self):
        self.offset, self.offset_src = core.sync_time(self.log)
        self.synced = True

    def _tick(self):
        now = dt.datetime.fromtimestamp(time.time() + self.offset)
        self.clock.config(text=now.strftime("%Y-%m-%d %H:%M:%S.") + str(now.microsecond // 100000))
        self.src_lbl.config(text="時間來源：" + self.offset_src)
        try:
            left = (dt.datetime.strptime(self.open_time.get().strip(), "%Y-%m-%d %H:%M:%S") - now).total_seconds()
            h, r = divmod(int(max(0, left)), 3600)
            self.countdown.config(text="已過開放時間" if left <= 0 else f"距離開放 {h // 24} 天 {h % 24:02d}:{r // 60:02d}:{r % 60:02d}")
        except ValueError:
            self.countdown.config(text="時間格式：2027-01-15 09:00:00")
        while not self.q.empty():
            kind, *a = self.q.get()
            if kind == "log":
                self.log_txt.insert("end", a[0] + "\n")
                self.log_txt.see("end")
            elif kind == "sys":
                self._apply_system(a[0])
            elif kind == "status":
                row, text = a
                row["status"] = text
                self._dirty = True
        if self.workers and not self._busy():
            self.workers = []
            for u in self.acct_state:
                self.acct_state[u] = "已結束"
            if any(w.get("status") for w in self.wishes):
                self._write_summary()
            self._running(False)
            self._dirty = True
        if self._dirty:
            self._draw_matrix()
            self._draw_days()
            self._draw_panel()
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
    def _groups(self, need_pw=True):
        """要執行的帳號：[(帳號, 密碼, [願望列])]。只含啟用中、而且有可送日期的帳號。"""
        todo = []
        for a in self.accts:
            rows = [w for w in self.wishes if w["uid"] == a["uid"]]
            ok = [w for w in rows if self._sendable(w["date"])]
            if not a["enabled"]:
                self.log(f"{a['uid']}：停用中，略過")
            elif not ok:
                self.log(f"{a['uid']}：沒有這次可以登記的日期，略過")
            else:
                skip = sorted({w["date"] for w in rows} - {w["date"] for w in ok})
                if skip:
                    self.log(f"{a['uid']}：不在這次開放範圍，不送出：{'、'.join(f'{d.month}/{d.day}' for d in skip)}")
                todo.append((a, ok))
        if not todo:
            return []
        if need_pw:
            miss = [a for a, _ in todo if not a["pw_same"] and not self.creds.get(a["uid"])]
            if miss:
                r = PasswordDialog(self, miss).result
                if r is None:
                    return []
                self.creds.update(r)
        out = []
        for a, rows in todo:
            pw = a["uid"] if a["pw_same"] else self.creds.get(a["uid"], "")
            if need_pw and not pw:
                self.log(f"{a['uid']}：沒有密碼，略過")
                continue
            out.append((a["uid"], pw if need_pw else "", rows))
        return out

    def _busy(self):
        return any(t.is_alive() for t in self.workers)

    def _opts(self, uid, pw, rows, **kw):
        return {"url": self.url.get().strip(), "user_id": uid, "password": pw,
                "wishes": [{"date": w["date"], "site": w["site"], "shift": w["shift"], "clinics": w["clinics"]} for w in rows],
                "keep_order": self.keep_order.get(), "sequential": self.sequential.get(),
                "capture": self.capture.get(), "headless": False, **kw}

    def _start(self, scheduled, auto=False):
        if self._busy():                      # 同一份清單只能執行一次，避免每個帳號開兩份互相搶
            return self.log("已經在執行中，這次啟動略過（不重複執行）")
        if not self._ensure_url():
            return messagebox.showwarning("提醒", "請先輸入系統網址")
        if not self.wishes:
            return self.log("清單是空的，沒有開始") if auto else messagebox.showwarning("提醒", "清單是空的，請先加入志願")
        open_ts = None
        if scheduled:
            try:
                open_ts = dt.datetime.strptime(self.open_time.get().strip(), "%Y-%m-%d %H:%M:%S").timestamp()
            except ValueError:
                return messagebox.showwarning("提醒", "開放時間格式應為 2027-01-15 09:00:00")
            late = time.time() + self.offset - open_ts
            if late > 0:
                if auto and late > OPEN_WINDOW:
                    return self.log("清單上的開放時段已經過了，沒有自動開始；請按「從系統更新」取得下次開放時間")
                if not auto and not messagebox.askyesno("提醒", "開放時間已過，要立即執行嗎？"):
                    return
                open_ts = None
        self.auto = "done"                    # 手動開始後，「自動排程」不再觸發第二次
        groups = self._groups()
        if not groups or self._busy():
            return self.log("沒有可以執行的帳號，沒有開始")
        for w in self.wishes:
            w["status"] = ""
        self._save()
        self.stop = threading.Event()
        self.acct_state = {}
        for uid, pw, rows in groups:
            for w in rows:
                w["status"] = "等待中"
            self.acct_state[uid] = "已排程" if open_ts else "執行中"
            self._launch(self._opts(uid, pw, rows, open_ts=open_ts, offset=self.offset, preload_sec=self.preload.get(),
                                    retry_sec=self.retry_sec.get()), rows)
        self.views.select(1)
        self._redraw()
        self.log(f"▶ {len(groups)} 個帳號同時" + (f"排程，{self.open_time.get().strip()} 送出；請勿關閉視窗、勿讓電腦睡眠"
                                          if open_ts else "立即執行"))

    def _test(self):
        """測試：每個帳號各載入系統、檢查 ID 與清單，不送出任何預約。"""
        if self._busy():
            return
        if not self._ensure_url():
            return messagebox.showwarning("提醒", "請先輸入系統網址")
        groups = self._groups(need_pw=False)
        if not groups:
            return messagebox.showwarning("提醒", "沒有可以測試的帳號（啟用中、而且有可排日期的志願）")
        self.stop = threading.Event()
        self.views.select(1)
        self.nb.select(1)
        self.log("開始測試（不會送出預約）")
        for uid, _, rows in groups:
            self.acct_state[uid] = "測試中"
            self._launch(self._opts(uid, "", rows, dry_run=True, keep_open=True), rows)
        self._redraw()

    def _launch(self, opts, rows):
        """一個帳號一個執行緒；狀態寫回清單中對應的那一列。"""
        uid = opts["user_id"]
        cls = reg_direct.DirectBooker if self.mode.get() == "direct" else reg_fast.FastBooker
        booker = cls(opts, lambda m: self.log(f"[{uid}] {m}"), self.stop,
                     on_status=lambda i, t: self.q.put(("status", rows[i], t)) if 0 <= i < len(rows) else None)
        self._start_thread(booker.run)

    def _capture_only(self):
        if not self._ensure_url():
            return
        self.stop = threading.Event()
        self.log("開啟網頁，請手動操作一輪（點日期、點班、輸入帳密）；結束按『停止』")
        booker = core.Booker({"url": self.url.get().strip(), "user_id": "", "password": ""}, self.log, self.stop)
        self._start_thread(lambda: booker.run_capture_only())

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
        for b in [self.btn_sched, self.btn_now, self.btn_test, self.btn_cap] + self.edit_btns:
            b.config(state="disabled" if on else "normal")
        self.btn_stop.config(state="normal" if on else "disabled")

    # ----------------------------------------------------------- 設定 ----
    KEYS = ("preload", "retry_sec", "capture", "mode", "sequential", "keep_order")

    def _save(self):
        data = {"url": self.url.get(), "open_time": self.open_time.get(), **{k: getattr(self, k).get() for k in self.KEYS}}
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
        for k in self.KEYS:
            if k in d:
                getattr(self, k).set(d[k])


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
