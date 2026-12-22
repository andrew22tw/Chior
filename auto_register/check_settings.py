#!/usr/bin/env python3
"""每日檢查：讀取 預班系統的開放設定（不送出任何預約、不讀取他人資料）。"""
import datetime as dt
import json
import os

from playwright.sync_api import sync_playwright

CHROME = "/opt/pw-browsers/chromium"

JS = r"""
() => new Promise(ok => google.script.run.withSuccessHandler(r => {
  if (!r) return ok({err: '回應空白'});
  const s = r.systemSettings || {};
  // 院區可能有啟用期間（locationList 的 startDate／endDate）；未啟用的院區不算名額
  const locs = (r.locationList && r.locationList.length) ? r.locationList : (r.locations || []).map(n => ({name: n}));
  const nShift = (r.shifts || []).length;
  const activeOn = (l, d) => (!l.startDate || d >= l.startDate) && (!l.endDate || d <= l.endDate);
  const capByDate = {};
  (r.scheduleDays || []).forEach(x => { capByDate[x.date] = locs.filter(l => activeOn(l, x.date)).length * nShift * 3; });
  const per = (r.locations || []).length * nShift * 3;
  const count = {};
  (r.bookings || []).forEach(b => { const k = String(b.date).slice(0, 7); count[k] = (count[k] || 0) + 1; });
  ok({mode: s.mode, openDay: s.openDay, start: s.openStartTime, end: s.openEndTime,
      days: (r.scheduleDays || []).map(d => [d.date, d.note || '']), count, per, capByDate,
      sites: locs.map(l => [l.name, l.startDate || '', l.endDate || ''])});
}).withFailureHandler(e => ok({err: String(e)})).getInitialData())
"""

TW = dt.timezone(dt.timedelta(hours=8))


def summarize(r):
    """算出下一次開放時間，以及那次開放可以預約的月份。"""
    now = dt.datetime.now(TW)
    day = int(r["openDay"])
    sh, sm = map(int, str(r["start"]).split(":")[:2])
    eh, em = map(int, str(r["end"]).split(":")[:2])
    y, m = now.year, now.month
    end_this = dt.datetime(y, m, day, eh, em, tzinfo=TW)
    if now > end_this:                                  # 這個月已經結束，下一次是下個月
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    nxt = dt.datetime(y, m, day, sh, sm, tzinfo=TW)
    ty, tm = (y + 1, 1) if m == 12 else (y, m + 1)      # 開放時預約「下個月」
    key = f"{ty}-{tm:02d}"
    days = [d for d, _ in r["days"] if d.startswith(key)]
    return {"mode": r["mode"], "open_rule": f"每月 {day} 日 {r['start']}–{r['end']}",
            "next_open": nxt.strftime("%Y-%m-%d %H:%M"), "is_open_now": nxt <= now <= nxt.replace(hour=eh, minute=em),
            "target_month": key, "target_days": [d[5:] for d in days],
            "target_booked": r["count"].get(key, 0),
            "target_capacity": sum(r.get("capByDate", {}).get(d, r["per"]) for d in days),
            "sites": [f"{n}（{a} 起啟用）" if a and a > key + "-31" else n for n, a, _ in r.get("sites", [])],
            "checked_at": now.strftime("%Y-%m-%d %H:%M")}


def fetch(url=None, chrome_path=None):
    """讀取系統開放設定與下次可預約月份的日期（唯讀）。回傳 dict；失敗時含 err。"""
    import reg_core as core
    url = url or os.environ.get("REG_URL", "")
    if not url:
        return {"err": "尚未設定系統網址（請在介面輸入，或設定環境變數 REG_URL）"}
    if chrome_path is None and os.path.exists(CHROME):
        chrome_path = CHROME
    with sync_playwright() as p:
        b = core.launch_browser(p, True, chrome_path)
        try:
            pg = b.new_page()
            pg.goto(url, wait_until="domcontentloaded", timeout=60000)
            fr = None
            for _ in range(400):
                for f in pg.frames:
                    try:
                        if f.evaluate("() => typeof google!=='undefined' && !!(google.script&&google.script.run)"):
                            fr = f
                            break
                    except Exception:
                        pass
                if fr:
                    break
                pg.wait_for_timeout(100)
            if not fr:
                return {"err": "系統網頁載入失敗"}
            for k in range(5):                  # 伺服器偶爾回空白或不完整的資料：再讀一次
                r = fr.evaluate(JS)
                if not r.get("err") and r.get("openDay") and r.get("start") and r.get("end"):
                    break
                pg.wait_for_timeout(2000 * (k + 1))
            else:
                return {"err": r.get("err") or "系統回傳的設定不完整，請稍後再試"}
            out = summarize(r)
            out["target_dates"] = [d for d, _ in r["days"] if d.startswith(out["target_month"])]
            return out
        finally:
            b.close()


if __name__ == "__main__":
    import sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    print(json.dumps(fetch(sys.argv[1] if len(sys.argv) > 1 else None), ensure_ascii=False))
