#!/usr/bin/env python3
"""
伺服器觀察器：開放前後持續讀取系統狀況，記錄變化，供下次調整策略。

記錄（不含任何姓名、員編）：
  - 每次讀取的時間、伺服器回應時間（毫秒）
  - 目標月份已被選走的格子數，以及「新被選走的格子」與系統記錄的登記時間
  - 系統設定（開放日、時間、院區、班別）是否有變
結束後輸出摘要：名額填滿曲線（逐分鐘）、每格被選走的時間、回應時間統計。

用法：
  REG_URL=系統網址 python reg_observe.py                       # 立即開始，觀察 30 分鐘
  python reg_observe.py --url 網址 --start "2026-12-15 08:58:00" --minutes 30
檔案：logs/<時間>_伺服器觀察.jsonl、logs/<時間>_伺服器觀察摘要.txt
"""
import argparse
import datetime as dt
import json
import os
import statistics
import threading
import time

import reg_core as core
from reg_direct import DirectClient

TW = dt.timezone(dt.timedelta(hours=8))


class Observer:
    def __init__(self, url, log=print, stop=None, minutes=30, interval=0.0, target_month=None):
        self.client = DirectClient(url)
        self.log = log
        self.stop = stop or threading.Event()
        self.minutes = minutes
        self.interval = interval
        self.target_month = target_month
        d = core.app_dir() / "logs"
        d.mkdir(exist_ok=True)
        stamp = dt.datetime.now(TW).strftime("%Y%m%d_%H%M%S")
        self.jsonl = d / f"{stamp}_伺服器觀察.jsonl"
        self.summary = d / f"{stamp}_伺服器觀察摘要.txt"

    @staticmethod
    def _settings(data):
        return {"system": data.get("systemSettings"), "locations": data.get("locations"),
                "locationList": data.get("locationList"), "shifts": [s.get("name") for s in data.get("shifts", [])]}

    def _month(self, data):
        if self.target_month:
            return self.target_month
        now = dt.datetime.now(TW)
        y, m = (now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)
        return f"{y}-{m:02d}"

    def run(self):
        end = time.time() + self.minutes * 60
        seen, first_seen, lat, counts, last_settings = {}, {}, [], [], None
        self.log(f"開始觀察伺服器 {self.minutes} 分鐘，紀錄存到 logs/{self.jsonl.name}")
        with open(self.jsonl, "a", encoding="utf-8") as fp:
            while time.time() < end and not self.stop.is_set():
                t0 = time.time()
                ok, data, ms = self.client.call("getInitialData")
                rec = {"t": dt.datetime.now(TW).isoformat(timespec="milliseconds"), "ms": ms, "ok": ok}
                if ok and isinstance(data, dict):
                    month = self._month(data)
                    bk = [b for b in data.get("bookings", []) if str(b.get("date", "")).startswith(month)]
                    cur = {}
                    for b in bk:
                        key = f"{b['date']}|{b['location']}|{b['shift']}|{b.get('clinicType') or '診1'}"
                        cur[key] = str(b.get("timestamp", ""))
                    new = [{"slot": k, "server_ts": v} for k, v in cur.items() if k not in seen]
                    gone = [k for k in seen if k not in cur]     # 被取消或改期
                    for n in new:
                        first_seen[n["slot"]] = (rec["t"], n["server_ts"])
                    seen = cur
                    st = self._settings(data)
                    rec.update({"month": month, "booked": len(cur), "new": new, "removed": gone})
                    if st != last_settings:
                        rec["settings"] = st
                        if last_settings is not None:
                            self.log(f"⚠ 系統設定改變：{st['system']}")
                        last_settings = st
                    lat.append(ms)
                    counts.append((rec["t"], len(cur)))
                    if new:
                        self.log(f"[觀察] 回應 {ms} ms；{month} 已選 {len(cur)} 格（新增 {len(new)}）")
                else:
                    rec["error"] = str(data)[:200]
                fp.write(json.dumps(rec, ensure_ascii=False) + "\n")
                fp.flush()
                wait = self.interval - (time.time() - t0)
                if wait > 0:
                    self.stop.wait(wait)
        self._write_summary(first_seen, lat, counts)

    def _write_summary(self, first_seen, lat, counts):
        lines = [f"伺服器觀察摘要（{dt.datetime.now(TW):%Y-%m-%d %H:%M}）", ""]
        if lat:
            lines += [f"讀取次數：{len(lat)}",
                      f"回應時間：最快 {min(lat)} ms、中位數 {int(statistics.median(lat))} ms、最慢 {max(lat)} ms", ""]
        if counts:
            lines.append("名額填滿曲線（每分鐘最後一次讀到的已選格數）：")
            per_min = {}
            for t, c in counts:
                per_min[t[11:16]] = c
            for k in sorted(per_min):
                lines.append(f"  {k}  {per_min[k]:4d}  " + "█" * min(60, per_min[k] // 2))
            lines.append("")
        if first_seen:
            lines.append("每格被選走的時間（依系統記錄的登記時間排序）：")
            for slot, (seen_t, srv) in sorted(first_seen.items(), key=lambda x: (x[1][1] or x[1][0])):
                d, loc, sh, cl = slot.split("|")
                lines.append(f"  系統時間 {srv or '?':20s} 觀察到 {seen_t[11:23]}  {d[5:]} {loc} {sh} {cl}")
        self.summary.write_text("\n".join(lines), encoding="utf-8")
        self.log(f"觀察結束，摘要存到 logs/{self.summary.name}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="觀察伺服器變化（不送出任何預約）")
    ap.add_argument("--url", default=os.environ.get("REG_URL", ""))
    ap.add_argument("--start", help="開始時間（台灣時間），例如 2026-12-15 08:58:00；不填＝立即")
    ap.add_argument("--minutes", type=float, default=30)
    ap.add_argument("--interval", type=float, default=0, help="兩次讀取之間額外等待秒數（預設 0＝讀完立即再讀）")
    ap.add_argument("--month", help="目標月份，例如 2027-01（預設：下個月）")
    a = ap.parse_args()
    if not a.url:
        raise SystemExit("請用 --url 或環境變數 REG_URL 提供系統網址")
    log = lambda m: print(f"[{dt.datetime.now(TW):%H:%M:%S}] {m}", flush=True)
    if a.start:
        t = dt.datetime.strptime(a.start, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TW).timestamp()
        off, _ = core.sync_time(log)
        core.wait_until(t, off, threading.Event(), lambda m: None)
    Observer(a.url, log, minutes=a.minutes, interval=a.interval, target_month=a.month).run()
