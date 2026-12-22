#!/usr/bin/env python3
"""
無介面版（雲端或排程用）：讀取 GUI 匯出的 wishes.json，時間到同時送出。

  REG_URL=系統網址 REG_ID=員編 REG_PW=密碼 python reg_run.py wishes.json
  python reg_run.py wishes.json            # 未設環境變數時會詢問（密碼不顯示）
  python reg_run.py wishes.json --now      # 不等開放時間，立即送出
  python reg_run.py wishes.json --dry-run  # 測試：不送出，只檢查系統、ID 與清單

帳號密碼只在記憶體中使用，不寫入任何檔案。
"""
import argparse
import datetime as dt
import getpass
import json
import os
import sys
from pathlib import Path

import reg_core as core
import reg_fast
import reg_direct

ap = argparse.ArgumentParser()
ap.add_argument("wishes")
ap.add_argument("--now", action="store_true", help="立即送出，不等開放時間")
ap.add_argument("--parallel", action="store_true", help="各天同時送出（預設：一次一班，完成後下一天）")
ap.add_argument("--mode", choices=["browser", "direct"], default="browser",
                help="browser＝開瀏覽器從系統網頁送出（預設）；direct＝不開瀏覽器，直接送出相同請求")
ap.add_argument("--refresh", type=float, default=0, help="直接模式：兩次讀取最新狀況之間的秒數（多個帳號分開執行時建議 5）")
ap.add_argument("--url", help="系統網址（也可用環境變數 REG_URL 或 wishes.json 的 url）")
ap.add_argument("--dry-run", action="store_true", help="測試：載入系統、檢查清單與 ID，不送出任何預約")
ap.add_argument("--open-time", help="覆寫開放時間，例如 2026-11-14 09:00:00（台灣時間）")
ap.add_argument("--chrome", default="/opt/pw-browsers/chromium" if Path("/opt/pw-browsers/chromium").exists() else None)
a = ap.parse_args()

data = json.loads(Path(a.wishes).read_text(encoding="utf-8"))
wishes = [{"date": dt.date.fromisoformat(w["date"]), "site": w["site"], "shift": w["shift"],
           "clinics": w.get("clinics") or ["診1", "診2", "備援"]} for w in data["wishes"]]
uid = os.environ.pop("REG_ID", "") or input("ID：").strip()
pw = os.environ.pop("REG_PW", "") or ("" if a.dry_run else getpass.getpass("密碼（不顯示）："))

open_ts = None
if not a.now and not a.dry_run:
    tw = dt.timezone(dt.timedelta(hours=8))          # 開放時間以台灣時間計，雲端主機時區不影響
    t = dt.datetime.strptime(a.open_time or data["open_time"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=tw)
    open_ts = t.timestamp()

_logdir = core.app_dir() / "logs"
_logdir.mkdir(exist_ok=True)
_logfile = _logdir / f"{dt.datetime.now().strftime('%Y%m%d_%H%M%S')}_{uid}_執行紀錄.log"


def log(m):
    line = f"[{dt.datetime.now().strftime('%H:%M:%S.%f')[:-3]}] {m}"
    print(line, flush=True)
    try:
        with open(_logfile, "a", encoding="utf-8") as fp:
            fp.write(line + "\n")
    except Exception:
        pass
offset, src = core.sync_time(log)
log(f"ID：{uid}；{len(wishes)} 筆；開放時間 {'立即' if open_ts is None else data.get('open_time')}")
url = a.url or os.environ.get("REG_URL") or data.get("url") or ""
if not url:
    sys.exit("請提供系統網址：--url、環境變數 REG_URL，或 wishes.json 的 url")
(reg_direct.DirectBooker if a.mode == "direct" else reg_fast.FastBooker)({"url": url, "user_id": uid, "password": pw,
                     "wishes": wishes, "keep_order": bool(data.get("keep_order")), "sequential": not a.parallel, "open_ts": open_ts, "offset": offset, "preload_sec": 40,
                     "retry_sec": 120, "capture": True, "headless": True, "keep_open": False,
                     "chrome_path": a.chrome, "dry_run": a.dry_run, "refresh_sec": a.refresh}, log=log).run()
