"""
後援模式：電腦版主攻時，雲端先只讀取、不送出，避免兩邊搶同一格、加重伺服器負擔。

觀察一組帳號在目標日期的預約筆數：
  - 自己的日期都登記到了 → 不需要接手，結束
  - 整組連續 idle_sec 秒都沒有新預約（電腦沒開、斷線或當掉）→ 接手
判斷「停住」一定要以成功讀到的資料為準；讀不到資料時不算停住。
"""
import threading
import time

import reg_core as core
from reg_direct import DirectClient


def wait_takeover(url, uid, dates, open_ts, offset, idle_sec, watch, log=print, stop=None, poll=10.0, max_sec=2700):
    """回傳 True＝該接手；False＝不需要接手（都登記到了，或超過觀察時間）。"""
    stop = stop or threading.Event()
    uid = uid.upper()
    group = {x.strip().upper() for x in watch} | {uid}
    want, dates = set(dates), sorted(set(dates))
    log(f"【後援模式】開放後先觀察 {len(group)} 個帳號；連續 {idle_sec:.0f} 秒沒有新預約才接手")
    core.wait_until(open_ts, offset, stop, log, "距離開放 ")
    client, best, last = DirectClient(url), -1, time.time()
    end = last + max_sec
    while time.time() < end and not stop.is_set():
        t0 = time.time()
        ok, data, _ = client.call("getInitialData")
        if ok and isinstance(data, dict):
            bk = [b for b in data.get("bookings", []) if str(b.get("empId", "")).upper() in group]
            mine = {b["date"] for b in bk if str(b["empId"]).upper() == uid} & want
            if mine == want:
                log(f"✓ {uid} 的 {len(want)} 天都已登記，不需要接手")
                return False
            month = {d[:7] for d in dates}
            n = sum(1 for b in bk if str(b["date"])[:7] in month)
            if n > best:
                if best >= 0:
                    log(f"主攻進行中：整組已登記 {n} 筆；{uid} 已有 {len(mine)}/{len(want)} 天")
                    last = time.time()
                best = n
            elif t0 - last >= idle_sec:      # 用送出讀取的時間判斷，不把讀取等待算成停住
                log(f"⚠ 主攻已 {t0 - last:.0f} 秒沒有新預約，{uid} 還缺 {len(want - mine)} 天 → 接手")
                return True
        stop.wait(max(1.0, min(poll, idle_sec / 2) - (time.time() - t0)))
    log("觀察時間結束，沒有接手")
    return False
