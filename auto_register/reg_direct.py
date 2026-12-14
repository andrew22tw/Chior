"""
直接連線模式：不開瀏覽器，直接送出和系統網頁相同的請求。

系統網頁裡的 google.script.run.<函式>(參數…) 實際上是：
    POST <網址去掉 /exec>/callback?nocache_id=<n>
    Content-Type: application/x-www-form-urlencoded
    X-Same-Domain: 1
    request=["<函式>","<參數陣列的 JSON 字串>",null,[0],null,null,null,0]
回應是 )]}' 開頭的 JSON，其中 ["op.exec",[0,"<函式回傳值的 JSON 字串>"]]。

規則和瀏覽器模式完全相同：不提早、已有預約跳過、被搶換下一格、送後查證、沒成功重送。
"""
import http.client
import json
import os
import re
import threading
import time
import datetime as dt
import urllib.parse

import reg_core as core
import reg_fast

RX_OK_DAYDONE = re.compile(r"一天只能|已經有預約|已有預約|當日已|同一天")
RX_TAKEN = re.compile(r"已被|額滿|已滿|被預約|已有人")
RX_AUTH = re.compile(r"密碼|查無|帳號|員工編號|驗證失敗")
RX_NOTOPEN = re.compile(r"未開放|尚未|開放時間|非開放|不在開放")


class DirectClient:
    """對系統送出 google.script.run 等效的請求。每個執行緒用自己的連線（預先建立，可重複使用）。"""

    def __init__(self, url):
        u = urllib.parse.urlsplit(url)
        self.scheme, self.host = u.scheme, u.netloc
        self.path_base = u.path.rsplit("/", 1)[0]
        self.referer = url
        self._n = 0
        self._lock = threading.Lock()
        self._local = threading.local()

    def _conn(self, fresh=False):
        c = getattr(self._local, "conn", None)
        if c is None or fresh:
            proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
            if self.scheme == "https" and proxy:
                p = urllib.parse.urlsplit(proxy)       # 經 HTTP 代理建立到系統的 TLS 通道
                c = http.client.HTTPSConnection(p.hostname, p.port or 80, timeout=60)
                c.set_tunnel(self.host, 443)
            elif self.scheme == "https":
                c = http.client.HTTPSConnection(self.host, timeout=60)
            else:
                c = http.client.HTTPConnection(self.host, timeout=60)
            self._local.conn = c
        return c

    def warm(self):
        """預先建立連線（含 TLS 握手），開放時不必再花這段時間。"""
        c = self._conn(fresh=True)
        c.connect()

    def call(self, fn, *args):
        """回傳 (ok, 結果或錯誤訊息, 毫秒)。ok=False 表示連線或系統錯誤。"""
        with self._lock:
            self._n += 1
            n = self._n
        body = urllib.parse.urlencode({"request": json.dumps(
            [fn, json.dumps(list(args), ensure_ascii=False), None, [0], None, None, None, 0],
            ensure_ascii=False, separators=(",", ":"))})
        headers = {"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8", "X-Same-Domain": "1",
                   "Referer": self.referer, "Origin": f"{self.scheme}://{self.host}", "User-Agent": "Mozilla/5.0"}
        t0 = time.time()
        for attempt in (1, 2):
            try:
                c = self._conn(fresh=(attempt == 2))
                c.request("POST", f"{self.path_base}/callback?nocache_id={n}", body=body.encode("utf-8"),
                          headers=headers)
                r = c.getresponse()
                raw = r.read().decode("utf-8", "replace")
                ms = int((time.time() - t0) * 1000)
                if r.status != 200:
                    return False, f"HTTP {r.status}", ms
                return self._parse(raw) + (ms,)
            except Exception as e:     # 連線斷了就重建一次
                err = str(e)
        return False, f"連線錯誤：{err}", int((time.time() - t0) * 1000)

    @staticmethod
    def _parse(raw):
        txt = raw.split("\n", 1)[1] if raw.startswith(")]}'") else raw
        data = json.loads(txt.strip())
        for item in data:
            if isinstance(item, list) and item and item[0] == "op.exec":
                status, payload = item[1][0], item[1][1]
                if status == 0:
                    return True, (json.loads(payload) if isinstance(payload, str) and payload[:1] in "{[\"" else payload)
                return False, str(payload)
        return False, f"無法解讀的回應：{raw[:120]}"


class DirectBooker(reg_fast.FastBooker):
    """直接連線版本；介面與 FastBooker 相同（GUI、命令列都可直接換用）。"""

    def __init__(self, opts, log=print, stop=None, on_status=None):
        self.o = opts
        self.log = log
        self.stop = stop or threading.Event()
        self.on_status = on_status or (lambda i, t: None)
        self.result = {}
        self.client = DirectClient(opts["url"])
        self.taken = set()          # 已被選走的格子 (日期, 院區, 班別, 診別)
        self.my_days = {}           # 這個帳號已有預約的日期 -> (院區, 班別, 診別)
        self._snap_lock = threading.Lock()

    # ------------------------------------------------------------------ 資料
    def _initial(self):
        ok, data, ms = self.client.call("getInitialData")
        if not ok or not isinstance(data, dict):
            raise RuntimeError(f"讀取系統資料失敗：{data}")
        return data, ms

    def _mine(self, data):
        uid = str(self.o["user_id"]).upper()
        return [[b["date"], b["location"], b["shift"], b.get("clinicType") or "診1"]
                for b in data.get("bookings", []) if str(b.get("empId", "")).upper() == uid]

    def _absorb(self, data):
        """把系統最新預約狀況記下來：哪些格子已被選走、這個帳號哪幾天已有預約。"""
        uid = str(self.o["user_id"]).upper()
        with self._snap_lock:
            for b in data.get("bookings", []):
                key = (b["date"], b["location"], b["shift"], b.get("clinicType") or "診1")
                self.taken.add(key)
                if str(b.get("empId", "")).upper() == uid:
                    self.my_days[b["date"]] = key[1:]

    def _refresher(self, done):
        """開放後在背景每隔幾秒讀一次系統最新預約狀況（另一條連線，不影響送出）。"""
        while not done.is_set() and not self.stop.is_set():
            try:
                ok, data, _ = self.client.call("getInitialData")
                if ok and isinstance(data, dict):
                    self._absorb(data)
            except Exception:
                pass
            done.wait(max(0.0, self.o.get("refresh_sec", 0.0)) or 0.05)

    def _dry_data(self, data):
        uid = str(self.o["user_id"]).upper()
        me = next((s for s in data.get("staffList", []) if str(s.get("empId", "")).upper() == uid), None)
        return {"settings": data.get("systemSettings"), "locations": data.get("locations", []),
                "shifts": [s.get("name") for s in data.get("shifts", [])],
                "locList": data.get("locationList", []),
                "days": [[d["date"], d.get("note", "")] for d in data.get("scheduleDays", [])],
                "me": {"name": me.get("name"), "zone": me.get("zone"), "batch": me.get("batch")} if me else None,
                "mine": self._mine(data),
                "taken": [[b["date"], b["location"], b["shift"], b.get("clinicType") or "診1"]
                          for b in data.get("bookings", [])]}

    # ------------------------------------------------------------- 單一日期
    def _status(self, kind, c, date, ms=None, msg=""):
        d = date[5:].replace("-", "/")
        sec = f"{ms/1000:.2f}s" if ms is not None else ""
        name = f"{d} {c['location']} {c['shift']} {c['clinic']}"
        text = {"ok": f"✓ {c['clinic']} 成功（{sec}）", "taken": f"… {c['clinic']} 已被選走，換下一個（{sec}）",
                "daydone": f"- 這天已有你的預約（{msg[:20]}）", "auth": f"✗ 帳號或密碼錯誤：{msg[:30]}",
                "notopen": "… 伺服器回覆尚未開放，重試中", "retry": f"… 未成功（{msg[:30]}），立即重送",
                "fail": f"✗ {c['clinic']} 失敗：{msg[:30]}（{sec}）"}[kind]
        self.log(f"{name}：{text}" + (f"  {msg}" if kind in ("ok", "fail") else ""))
        if not str(self.result.get(c["idx"], "")).startswith("✓"):
            self.result[c["idx"]] = text
            self.on_status(c["idx"], text)

    def _one_day(self, day, go, deadline, out, stop_all, warm=True):
        """一個日期：依候選順序送出，邏輯與瀏覽器模式的 ORCH_JS 相同。"""
        if warm:
            try:
                self.client.warm()
            except Exception:
                pass
        go.wait()
        for c in day["cands"]:
            tries = 0
            with self._snap_lock:
                mine = self.my_days.get(day["date"])
                gone = (day["date"], c["location"], c["shift"], c["clinic"]) in self.taken
            if mine:          # 這個帳號這天已經有預約（例如另一台電腦先登記成功）→ 整天跳過
                self._status("daydone", c, day["date"], 0, f"已有預約 {mine[0]} {mine[1]} {mine[2]}")
                out[day["date"]] = "daydone"
                return
            if gone:          # 送出前就知道這格已被選走 → 不送，立刻下一個選擇
                d = day["date"][5:].replace("-", "/")
                self.log(f"{d} {c['location']} {c['shift']} {c['clinic']}：已被選走（最新狀況），跳過不送")
                continue
            while not stop_all.is_set() and not self.stop.is_set():
                self.log(f"→ 送出 {day['date'][5:].replace('-', '/')} {c['location']} {c['shift']} {c['clinic']}")
                ok, res, ms = self.client.call("createBooking", day["date"], c["location"], c["shift"], c["clinic"],
                                               self.o["user_id"], self.o["password"])
                msg = str(res.get("message", "")) if ok and isinstance(res, dict) else str(res)
                if ok and isinstance(res, dict) and res.get("success"):
                    self._status("ok", c, day["date"], ms, msg)
                    out[day["date"]] = "ok"
                    return
                if RX_OK_DAYDONE.search(msg):
                    self._status("daydone", c, day["date"], ms, msg)
                    out[day["date"]] = "daydone"
                    return
                if RX_TAKEN.search(msg):
                    with self._snap_lock:
                        self.taken.add((day["date"], c["location"], c["shift"], c["clinic"]))
                    self._status("taken", c, day["date"], ms, msg)
                    break
                if RX_AUTH.search(msg):
                    stop_all.set()
                    self._status("auth", c, day["date"], ms, msg)
                    out[day["date"]] = "auth"
                    return
                if RX_NOTOPEN.search(msg) and time.time() < deadline:
                    self._status("notopen", c, day["date"], ms, msg)
                    time.sleep(0.3)
                    continue
                if tries < 3:
                    tries += 1
                    self._status("retry", c, day["date"], ms, msg)
                    continue
                self._status("fail", c, day["date"], ms, msg)
                break
            if stop_all.is_set() or self.stop.is_set():
                out[day["date"]] = "stopped"
                return
        self.log(f"✗ {day['date'][5:]}：清單上的班都沒有登記成功")
        out[day["date"]] = "none"

    # ------------------------------------------------------------------ 主程式
    def run(self):
        o = self.o
        plan = reg_fast.build_plan(o["wishes"], o.get("keep_order", False))
        open_ts, off = o.get("open_ts"), o.get("offset", 0.0)
        try:
            if open_ts:
                core.wait_until(open_ts - o.get("preload_sec", 30), off, self.stop, self.log, "距離預先連線 ")
            self.log("【直接連線模式】讀取系統資料…")
            data, ms = self._initial()
            self._absorb(data)
            self.log(f"系統回應 {ms/1000:.1f} 秒")
            if o.get("dry_run"):
                self.log("【測試模式】不會送出任何預約")
                self.dry_report(self._dry_data(data))
                self.log("測試完成（沒有送出任何預約）")
                return
            booked = {b[0]: b for b in self._mine(data)}
            for d in [d for d in plan if d["date"] in booked]:
                b = booked[d["date"]]
                self.log(f"- {d['date'][5:]} 已有預約（{b[1]} {b[2]} {b[3]}），跳過這一天")
                for c in d["cands"]:
                    self.result[c["idx"]] = "skip"
                    self.on_status(c["idx"], f"- 已有預約：{b[1]} {b[2]} {b[3]}，跳過")
            plan = [d for d in plan if d["date"] not in booked]
            if not plan:
                self.log("清單上的日期都已有預約，不需要送出")
                return

            t0 = time.time()
            todo, rounds, mine = plan, o.get("max_rounds", 3), None
            for rnd in range(1, rounds + 1):
                go, stop_all, out = threading.Event(), threading.Event(), {}
                deadline = time.time() + o.get("retry_sec", 90) + (max(0, open_ts - time.time() - off) if open_ts and rnd == 1 else 0)
                if o.get("sequential", True):
                    # 一次一班：同一條連線依序處理，這一天完成才處理下一天
                    def seq_run(days=todo):
                        try:
                            self.client.warm()
                        except Exception:
                            pass
                        for i, d in enumerate(days):
                            if stop_all.is_set() or self.stop.is_set():
                                break
                            self._one_day(d, go, deadline, out, stop_all, warm=False)
                    ths = [threading.Thread(target=seq_run, daemon=True)]
                else:
                    ths = [threading.Thread(target=self._one_day, args=(d, go, deadline, out, stop_all), daemon=True)
                           for d in todo]
                for t in ths:
                    t.start()          # 各自先建好連線，等 go 訊號
                if open_ts and rnd == 1:
                    margin = o.get("safety_sec", core.SYNC_UNCERTAINTY)
                    if margin > 0.001:
                        self.log(f"校時誤差約 {margin*1000:.0f} ms，晚 {margin*1000:.0f} ms 送出以確保不提早")
                    core.wait_until(open_ts + margin, off, self.stop, self.log, "距離開放 ")
                    t0 = time.time()
                now = dt.datetime.fromtimestamp(time.time() + off).strftime("%H:%M:%S.%f")[:-3]
                self.log(f"[標準時間 {now}] 第 {rnd} 輪" + ("依序送出（一次一班）" if o.get("sequential", True) else "同時送出")
                         + f" {len(todo)} 天：" + "、".join(x["date"][5:] for x in todo))
                go.set()
                snap_done = threading.Event()
                ref = threading.Thread(target=self._refresher, args=(snap_done,), daemon=True)
                ref.start()
                for t in ths:
                    t.join()
                snap_done.set()
                okn = sum(1 for d in todo if out.get(d["date"]) == "ok")
                self.log(f"第 {rnd} 輪：{okn}/{len(todo)} 天回報成功（累計 {time.time() - t0:.1f} 秒）")
                if "auth" in out.values():
                    self.log("帳號或密碼錯誤，不再重送")
                    break
                self.log("向系統查證預約紀錄…")
                try:
                    data, _ = self._initial()
                    mine = self._mine(data)
                except Exception as e:
                    self.log(f"  查證失敗（{e}），改以伺服器回報為準")
                    todo = [d for d in todo if out.get(d["date"]) not in ("ok", "daydone")]
                    mine = None
                else:
                    have = {b[0]: b for b in mine}
                    for d in plan:
                        if d["date"] in have:
                            b = have[d["date"]]
                            for c in d["cands"]:
                                if (c["location"], c["shift"], c["clinic"]) == (b[1], b[2], b[3]):
                                    self.result[c["idx"]] = f"✓ 已確認：{b[3]}"
                                    self.on_status(c["idx"], f"✓ 系統已確認：{b[1]} {b[2]} {b[3]}")
                    todo = [d for d in plan if d["date"] not in have]
                if not todo:
                    self.log("✓ 全部日期都已在系統中確認")
                    break
                if rnd < rounds:
                    self.log(f"⚠ 系統中仍沒有：{'、'.join(d['date'][5:] for d in todo)} → 立即重送（第 {rnd + 1} 輪）")
                else:
                    self.log(f"✗ 重送 {rounds} 輪後仍沒有：{'、'.join(d['date'][5:] for d in todo)}")
            for i, _ in enumerate(o["wishes"]):
                if i not in self.result:
                    self.on_status(i, "（同一天已有其他候選成功或未輪到）")
            if isinstance(mine, list):
                for b in sorted(mine):
                    self.log(f"  系統紀錄：{b[0]} {b[1]} {b[2]} {b[3]}")
        except core.Stopped:
            self.log("已停止")
        except Exception as e:
            self.log(f"錯誤：{e}")
        finally:
            o["password"] = ""
