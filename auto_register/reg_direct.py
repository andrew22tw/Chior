"""
直接連線模式：不開瀏覽器，直接送出和系統網頁相同的請求。

系統網頁裡的 google.script.run.<函式>(參數…) 實際上是：
    POST <網址去掉 /exec>/callback?nocache_id=<n>
    Content-Type: application/x-www-form-urlencoded
    X-Same-Domain: 1
    request=["<函式>","<參數陣列的 JSON 字串>",null,[0],null,null,null,0]
回應是 )]}' 開頭的 JSON，其中 ["op.exec",[0,"<函式回傳值的 JSON 字串>"]]。

規則和瀏覽器模式完全相同：不提早、已有預約跳過、被搶換下一格、送後查證、沒成功重送。
伺服器忙碌、回應空白或連線中斷時，只要那一格還沒被選走就繼續送同一格，不會提早放棄。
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

RX_OK_DAYDONE = re.compile(r"一天只能|一天限|限預約一個|已經有預約|已經有登記|已有預約|已有登記|當日已|同一天")
RX_TAKEN = re.compile(r"已被|額滿|已滿|被預約|已有人")
RX_AUTH = re.compile(r"密碼|查無|帳號|員工編號|驗證失敗")
RX_NOTOPEN = re.compile(r"未開放|尚未|開放時間|非開放|不在開放")
# 暫時性的失敗：和這一格有沒有名額無關，要繼續送同一格
RX_TRANSIENT = re.compile(r"忙碌|稍後再試|回應空白|連線錯誤|逾時|HTTP (?:429|5\d\d)|time[d ]*out|too many|simultaneous|lock", re.I)
PERSIST_SEC = 1500      # 暫時性失敗最多堅持多久（從開放時間起算）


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
        ms = lambda: int((time.time() - t0) * 1000)
        for attempt in (1, 2):
            try:
                c = self._conn(fresh=(attempt == 2))
                c.request("POST", f"{self.path_base}/callback?nocache_id={n}", body=body.encode("utf-8"),
                          headers=headers)
                r = c.getresponse()
                raw = r.read().decode("utf-8", "replace")
            except Exception as e:
                self._drop()
                err = str(e) or type(e).__name__
                # 閒置連線被關閉會立刻失敗，重建一次；等很久才失敗的交給上層先查證再決定
                if attempt == 1 and time.time() - t0 < 3:
                    continue
                return False, f"連線錯誤：{err}", ms()
            if r.status != 200:
                return False, f"HTTP {r.status}", ms()
            return self._parse(raw) + (ms(),)      # 解讀失敗不在這裡重送，避免同一筆送兩次

    def _drop(self):
        c = getattr(self._local, "conn", None)
        self._local.conn = None
        try:
            c and c.close()
        except Exception:
            pass

    @staticmethod
    def _parse(raw):
        """伺服器有時很快回一個沒有內容的回應；標成「回應空白」並附上原文片段，方便之後分析。"""
        try:
            txt = raw.split("\n", 1)[1] if raw.startswith(")]}'") else raw
            for item in json.loads(txt.strip()):
                if isinstance(item, list) and len(item) > 1 and item[0] == "op.exec" and item[1]:
                    status, payload = item[1][0], item[1][1]
                    if status != 0:
                        return False, str(payload)
                    if isinstance(payload, str) and payload[:1] in ("{", "[", '"'):
                        payload = json.loads(payload)
                    if payload is not None:
                        return True, payload
        except Exception:
            pass
        return False, "回應空白：" + re.sub(r"\s+", " ", raw)[:160]


class SharedReader:
    """開放後在背景持續讀取最新預約狀況。同一個程式內的所有帳號共用一個讀取，
    更新速度不變，但不會每個帳號各讀一份、佔用伺服器同時處理的名額。"""
    _lock = threading.Lock()
    _groups = {}                # 網址 -> 正在使用的 DirectBooker

    @classmethod
    def join(cls, booker):
        url = booker.o["url"]
        with cls._lock:
            first = url not in cls._groups
            cls._groups.setdefault(url, []).append(booker)
            if first:
                threading.Thread(target=cls._loop, args=(url,), daemon=True).start()

    @classmethod
    def leave(cls, booker):
        with cls._lock:
            g = cls._groups.get(booker.o["url"], [])
            if booker in g:
                g.remove(booker)

    @classmethod
    def _loop(cls, url):
        client = DirectClient(url)
        while True:
            with cls._lock:
                users = [b for b in cls._groups[url] if not b.stop.is_set()]
                if not users:
                    del cls._groups[url]
                    return
            ok, data, _ = client.call("getInitialData")
            ok = ok and isinstance(data, dict)
            if ok:
                with cls._lock:
                    users = list(cls._groups[url])      # 讀取期間才加入的帳號也一起更新
                for b in users:
                    b._absorb(data)
            time.sleep(max(min((b.o.get("refresh_sec", 0.0) for b in users), default=0.0), 0.05 if ok else 0.5))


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

    def _initial_retry(self, tries=6, until=None):
        """讀取系統資料；讀不到就再讀，不因一次空白回應就放棄。"""
        n = 0
        while True:
            n += 1
            try:
                return self._initial()
            except Exception as e:
                if self.stop.is_set() or (until is None and n >= tries) or (until is not None and time.time() >= until):
                    raise
                self.log(f"  第 {n} 次讀取失敗，再讀一次（{str(e)[:60]}）")
                self.stop.wait(min(0.5 * n, 2))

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
                "busy": f"… {c['clinic']} {'伺服器忙碌' if '忙碌' in msg else msg[:4]}（{sec}），繼續送同一格",
                "fail": f"✗ {c['clinic']} 失敗：{msg[:30]}（{sec}）"}[kind]
        self.log(f"{name}：{text}" + (f"  {msg}" if kind in ("ok", "fail") else ""))
        if not str(self.result.get(c["idx"], "")).startswith("✓"):
            self.result[c["idx"]] = text
            self.on_status(c["idx"], text)

    def _one_day(self, day, go, deadline, out, stop_all, persist, warm=True):
        """一個日期：依候選順序送出，邏輯與瀏覽器模式的 ORCH_JS 相同。"""
        if warm:
            try:
                self.client.warm()
            except Exception:
                pass
        go.wait()
        for c in day["cands"]:
            tries = busy = 0
            while not stop_all.is_set() and not self.stop.is_set():
                # 每次送出前（包括重送）都看最新狀況
                with self._snap_lock:
                    mine = self.my_days.get(day["date"])
                    gone = (day["date"], c["location"], c["shift"], c["clinic"]) in self.taken
                if mine:      # 這天已經有預約（前一次其實成功，或另一台電腦先登記）→ 整天完成
                    self._status("daydone", c, day["date"], 0, f"已有預約 {mine[0]} {mine[1]} {mine[2]}")
                    out[day["date"]] = "daydone"
                    return
                if gone:      # 已被選走 → 不送，立刻下一個選擇
                    d = day["date"][5:].replace("-", "/")
                    self.log(f"{d} {c['location']} {c['shift']} {c['clinic']}：已被選走（最新狀況），跳過不送")
                    break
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
                if RX_TRANSIENT.search(msg) and time.time() < persist:
                    busy += 1
                    self._status("busy", c, day["date"], ms, msg)
                    if "回應空白" in msg and busy in (1, 20):
                        self.log(f"  伺服器原文：{msg[5:]}")
                    if ms < 3000:          # 很快就被退回時稍等再送，越多次等越久（最多 1.5 秒）
                        self.stop.wait(min(0.2 * busy, 1.5))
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

    def _preread(self, open_ts, off):
        """開放前先讀一次系統資料。讀太慢或讀不到時不能拖過開放時間：先照清單送出，資料由背景更新補上。"""
        box = {}

        def work():
            try:
                box["r"] = self._initial_retry(until=open_ts - off if open_ts else None)
            except Exception as e:
                box["e"] = e
        t = threading.Thread(target=work, daemon=True)
        t.start()
        while t.is_alive():
            if self.stop.is_set():
                raise core.Stopped()
            if open_ts and time.time() + off >= open_ts - 1:
                break
            t.join(0.1)
        if "r" in box:
            data, ms = box["r"]
            self._absorb(data)
            self.log(f"系統回應 {ms/1000:.1f} 秒")
            return data
        if not open_ts and self.o.get("dry_run"):
            raise box.get("e") or RuntimeError("讀取系統資料失敗")
        self.log("⚠ 開放前沒有讀到系統資料，直接照清單送出（已有預約的日期伺服器會自動擋下）")
        return {}

    # ------------------------------------------------------------------ 主程式
    def run(self):
        o = self.o
        plan = reg_fast.build_plan(o["wishes"], o.get("keep_order", False))
        open_ts, off = o.get("open_ts"), o.get("offset", 0.0)
        try:
            if open_ts:
                core.wait_until(open_ts - o.get("preload_sec", 30), off, self.stop, self.log, "距離預先連線 ")
            self.log("【直接連線模式】讀取系統資料…")
            data = self._preread(open_ts, off)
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
            persist = max(time.time(), (open_ts - off) if open_ts else 0) + o.get("persist_sec", PERSIST_SEC)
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
                            self._one_day(d, go, deadline, out, stop_all, persist, warm=False)
                    ths = [threading.Thread(target=seq_run, daemon=True)]
                else:
                    ths = [threading.Thread(target=self._one_day, args=(d, go, deadline, out, stop_all, persist), daemon=True)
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
                SharedReader.join(self)
                try:
                    for t in ths:
                        t.join()
                finally:
                    SharedReader.leave(self)
                okn = sum(1 for d in todo if out.get(d["date"]) == "ok")
                self.log(f"第 {rnd} 輪：{okn}/{len(todo)} 天回報成功（累計 {time.time() - t0:.1f} 秒）")
                if "auth" in out.values():
                    self.log("帳號或密碼錯誤，不再重送")
                    break
                self.log("向系統查證預約紀錄…")
                try:
                    data, _ = self._initial_retry()
                    self._absorb(data)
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
