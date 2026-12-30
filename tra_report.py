"""臺鐵誤點報報：查交通部 TDX 的臺鐵即時誤點，以 LINE 卡片（Flex Message）推給所有好友。

班次（台灣時間，只在人事行政總處辦公日曆的「上班日」推；週末、國定假日不推，補班日要推）：
  回程 17:30 推一張合併卡：277 自強（臺北→樹林）＋ 4191（臺北→鶯歌）（2026-12-21 起合併）
  啟動時已超過 17:30 就放棄不送（2026-12-30 使用者訂，凌晨絕不推）
  （去程 4152 已於 2026-12-02 取消自動排程，設定保留，手動測試仍可選 am）
定時報推出後，每 3 分鐘查一次各班。任一班符合以下情況，就再推一張「誤點更新」合併卡：
  1. 誤點分鐘數與該班「上一則推出的數字」相差達門檻（2026-12-21 使用者訂，依目前誤點分段）：
       未滿 10 分 → 差 2 分；10～29 分 → 差 5 分；30 分以上 → 差 10 分
     每班每天最多因誤點推 4 張更新卡，第 4 張加註之後不再更新
  2. 停駛（一定推，不受上限限制）
何時停止盯車（每班各自判斷，全部結束才停）：
  準點時到表定開車時間就停；誤點時盯到列車從上車站開出（使用者已上車）為止。

需要的環境變數：
  TDX_CLIENT_ID、TDX_CLIENT_SECRET   交通部 TDX 金鑰
  LINE_CHANNEL_ACCESS_TOKEN           LINE 機器人金鑰（傳給所有好友）
  PLAN_DATE=2026-12-30                這次排程原本屬於哪一天（台灣日期，由 tra.yml 算好傳入）；排程沒有這個值就不送
選用（手動測試用）：
  TRIP=am / pm      指定去程或回程，只有手動測試有效；排程一律回程（pm）
  TEST=1            測試：不等時間、不看是否上班日、只推一張不盯車
  DRY_RUN=1         只印出內容，不推 LINE
  FAKE_DELAY=8      測試：第一班模擬誤點 8 分，推一張定時卡＋一張誤點更新卡
"""

import csv
import datetime
import io
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

TZ = datetime.timezone(datetime.timedelta(hours=8))  # 台灣時間
WEEKDAYS = "一二三四五六日"

# 每趟（去程／回程）一張卡，卡上可放多班車，依開車先後排
TRIPS = {
    "am": {"label": "去程", "send": (6, 45), "trains": [
        {"train": "4152", "from": ("1070", "鶯歌"), "to": ("1000", "臺北")},
    ]},
    "pm": {"label": "回程", "send": (17, 30), "trains": [
        # 2026-12-21 新增：277 自強 臺北 17:35 到／17:38 開 → 樹林 17:54（使用者在樹林轉車）
        {"train": "277", "from": ("1000", "臺北"), "to": ("1040", "樹林")},
        {"train": "4191", "from": ("1000", "臺北"), "to": ("1070", "鶯歌")},
    ]},
}
DELAY_ALERT = 5          # 誤點達此分鐘數，卡片顯示橘色
# 誤點分鐘數與上一則推出的數字相差達門檻就推更新卡；門檻依目前誤點分段：(目前誤點未滿, 門檻)
CHANGE_STEPS = ((10, 2), (30, 5))
CHANGE_ALERT_MAX = 10    # 誤點 30 分以上的門檻
MAX_UPDATES = 4          # 每班每天最多因誤點推幾張更新卡（停駛不受限）
POLL_SECONDS = 180       # 盯車間隔（3 分鐘）
MAX_MONITOR_HOURS = 3    # 盯車最久時間（保險）
SEND_GRACE_SECONDS = 60  # 17:30 起最多花 1 分鐘查資料、重試；超過就放棄不送定時報、不補送（2026-12-30 使用者訂）

TOKEN_URL = "https://tdx.transportdata.tw/auth/realms/TDXConnect/protocol/openid-connect/token"
TDX_API = "https://tdx.transportdata.tw/api/basic"
LINE_BROADCAST_URL = "https://api.line.me/v2/bot/message/broadcast"
LINE_VALIDATE_URL = "https://api.line.me/v2/bot/message/validate/broadcast"  # 只檢查格式，不送出
CALENDAR_DATASET_URL = "https://data.gov.tw/api/v2/rest/dataset/14718"
# 政府資料開放平臺會擋 Python 預設的連線身分（403），改用一般瀏覽器身分
BROWSER_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

STATION_STATUS = {0: "進站中", 1: "停靠中", 2: "已離站"}

# Q 版卡片配色（與天氣報報同系列）
C_BG = "#FFF8EC"
C_HEADER = "#7BC6A4"      # 定時報標題：薄荷綠
C_HEADER_ALERT = "#FF8A80"  # 誤點更新標題：珊瑚紅
C_TEXT = "#4A3B35"
C_SUB = "#9C8579"
C_LINE = "#E8DCCF"        # 班次之間的分隔線
STATUS_STYLE = {  # 狀態：(底色, 字色)
    "ok": ("#E3F6EA", "#2E9E5B"),
    "minor": ("#FFF8D6", "#B8860B"),  # 誤點 1～4 分：黃色
    "late": ("#FFF0DC", "#E8841A"),
    "stop": ("#FFE3E3", "#E0443E"),
    "wait": ("#EEF0F4", "#6B7280"),
    "err": ("#EEF0F4", "#6B7280"),    # 這班暫時查不到資料
}
RUNNING = ("ok", "minor", "late")  # 列車行駛中的狀態


# ---------- 共用 ----------

def log(msg):
    print(f"[{datetime.datetime.now(TZ):%H:%M:%S}] {msg}", flush=True)


def http_json(req, retries=4):
    for attempt in range(1, retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if attempt == retries:
                raise
            # TDX 免費帳號查太頻繁會回 429，依對方指示的秒數等候
            wait = int(e.headers.get("Retry-After") or 0) or 10 * attempt
            log(f"第 {attempt} 次請求失敗（{e}），{wait} 秒後重試")
            time.sleep(wait)
        except Exception as e:  # noqa: BLE001
            if attempt == retries:
                raise
            log(f"第 {attempt} 次請求失敗（{e}），{10 * attempt} 秒後重試")
            time.sleep(10 * attempt)


def at_today(hhmm, day):
    h, m = map(int, hhmm.split(":"))
    return datetime.datetime.combine(day, datetime.time(h, m), tzinfo=TZ)


# ---------- 上班日判斷（人事行政總處辦公日曆表） ----------

def fetch_dgpa_calendar(year):
    """下載人事行政總處該年度辦公日曆表，回傳 {"YYYYMMDD": (是否放假, 備註)}。"""
    roc_year = year - 1911
    meta = http_json(urllib.request.Request(CALENDAR_DATASET_URL, headers=BROWSER_UA))
    candidates = [
        d["resourceDownloadUrl"]
        for d in meta["result"]["distribution"]
        if d.get("resourceFormat", "").upper() == "CSV"
        and d.get("resourceDescription", "").startswith(f"{roc_year}年")
        and "辦公日曆表" in d["resourceDescription"]
        and "Google" not in d["resourceDescription"]
    ]
    if not candidates:
        raise RuntimeError(f"開放平臺上還沒有 {roc_year} 年的辦公日曆表")
    req = urllib.request.Request(candidates[-1], headers=BROWSER_UA)
    with urllib.request.urlopen(req, timeout=30) as resp:  # 同年度取最新一份
        raw = resp.read()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp950")
    calendar = {}
    for row in csv.reader(io.StringIO(text)):
        if len(row) >= 3 and row[0].strip().isdigit():
            calendar[row[0].strip()] = (row[2].strip() == "2", row[3].strip() if len(row) > 3 else "")
    return calendar


def is_workday(day):
    """上班日才推（處理國定假日、補假、補班）。日曆表抓不到時，退回用「週一到週五」判斷。"""
    try:
        calendar = fetch_dgpa_calendar(day.year)
        key = day.strftime("%Y%m%d")
        if key in calendar:
            is_holiday, note = calendar[key]
            log(f"辦公日曆表 {key}：{'放假' if is_holiday else '上班'} {note}")
            return not is_holiday
        log(f"辦公日曆表裡找不到 {key}，改用星期判斷")
    except Exception as e:  # noqa: BLE001
        log(f"讀取辦公日曆表失敗（{e}），改用星期判斷")
    return day.weekday() < 5


# ---------- TDX 臺鐵資料 ----------

class TDX:
    def __init__(self):
        self.token, self.expire = None, 0

    def _auth(self):
        if self.token and time.time() < self.expire - 300:
            return
        body = urllib.parse.urlencode({
            "grant_type": "client_credentials",
            "client_id": os.environ["TDX_CLIENT_ID"],
            "client_secret": os.environ["TDX_CLIENT_SECRET"],
        }).encode()
        req = urllib.request.Request(TOKEN_URL, data=body, method="POST",
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        data = http_json(req)
        self.token, self.expire = data["access_token"], time.time() + data.get("expires_in", 3600)

    def get(self, path, **params):
        self._auth()
        time.sleep(2)  # 免費帳號有次數限制，查詢間隔拉開
        params.setdefault("$format", "JSON")
        req = urllib.request.Request(f"{TDX_API}{path}?{urllib.parse.urlencode(params)}",
                                     headers={"Authorization": f"Bearer {self.token}"})
        return http_json(req)


def get_timetable(tdx, tr, day):
    """今日時刻表：回傳上下車站表定時間、車種、停駛與否。"""
    data = tdx.get(f"/v3/Rail/TRA/DailyTrainTimetable/Today/TrainNo/{tr['train']}")
    tables = data.get("TrainTimetables", [])
    if not tables:
        return None
    info, stops = tables[0]["TrainInfo"], tables[0]["StopTimes"]
    by_id = {s["StationID"]: s for s in stops}
    f, t = by_id.get(tr["from"][0]), by_id.get(tr["to"][0])
    if not f or not t:
        return None
    seq = {s["StationID"]: s["StopSequence"] for s in stops}
    return {
        "type": info["TrainTypeName"]["Zh_tw"],
        "head": info.get("TripHeadSign") or f"往{info['EndingStationName']['Zh_tw']}",
        "dep": at_today(f["DepartureTime"], day),     # 上車站開車
        "arr_from": at_today(f["ArrivalTime"], day),  # 列車到上車站
        "arr_to": at_today(t["ArrivalTime"], day),    # 到下車站
        "suspended": bool(info.get("SuspendedFlag") or f.get("SuspendedFlag") or t.get("SuspendedFlag")),
        "seq": seq,
    }


def get_live(tdx, tr):
    """列車即時位置與誤點；列車還沒開或已收班時回傳 None。"""
    data = tdx.get(f"/v3/Rail/TRA/TrainLiveBoard/TrainNo/{tr['train']}")
    boards = data.get("TrainLiveBoards", [])
    if not boards:
        return None
    # TDX 有時同一車次回傳多筆（同站同時間、誤點分鐘不同），取誤點最多的那筆，寧可報多不要報少
    if len(boards) > 1:
        log(f"{tr['train']} 同車次有多筆即時資料：" + "、".join(
            f"{(x.get('StationName') or {}).get('Zh_tw', '')} 誤點{x.get('DelayTime')}分" for x in boards))
    b = max(boards, key=lambda x: int(x.get("DelayTime") or 0))
    return {
        "delay": int(b.get("DelayTime") or 0),
        "station_id": b.get("StationID"),
        "station": (b.get("StationName") or {}).get("Zh_tw", ""),
        "status": STATION_STATUS.get(b.get("TrainStationStatus"), ""),
    }


def get_alerts(tdx):
    """全線營運狀況：只回傳「不正常」的通報標題。"""
    try:
        data = tdx.get("/v3/Rail/TRA/Alert")
    except Exception as e:  # noqa: BLE001
        log(f"讀取營運通阻失敗：{e}")
        return []
    return [a.get("Title", "") for a in data.get("Alerts", []) if a.get("Status") != 1]


def snapshot(tdx, tr, day):
    """查一班車目前狀態。查詢失敗時回傳 error，讓其他班照常顯示。"""
    try:
        tt = get_timetable(tdx, tr, day)
        live = get_live(tdx, tr) if tt and not tt["suspended"] else None
    except Exception as e:  # noqa: BLE001
        log(f"{tr['train']} 查詢失敗：{e}")
        return {"tt": None, "live": None, "error": True}
    if tt is None:
        log(f"{tr['train']} 今日時刻表查不到這班車（或沒停靠上下車站），以停駛通報")
    return {"tt": tt, "live": live}


def status_of(snap):
    """回傳 (種類, 誤點分鐘)。種類：stop 停駛 / wait 尚未發車 / ok 準點（0 分）/
    minor 小誤點（1～4 分，黃色）/ late 誤點（5 分以上，橘色）/ err 暫時查不到。"""
    if snap.get("error"):
        return "err", None
    tt, live = snap["tt"], snap["live"]
    if tt is None or tt["suspended"]:
        return "stop", None
    if live is None:
        return "wait", 0
    d = live["delay"]
    return ("late" if d >= DELAY_ALERT else "minor" if d > 0 else "ok"), d


def left_boarding(snap, tr):
    """列車已從上車站開出（上車站顯示已離站，或已在上車站之後的車站）＝使用者已上車。"""
    tt, live = snap["tt"], snap["live"]
    if not tt or not live or live["station_id"] not in tt["seq"]:
        return False
    here, board = tt["seq"][live["station_id"]], tt["seq"][tr["from"][0]]
    return here > board or (here == board and live["status"] == "已離站")


def too_late(snap):
    """保險：已超過預計開車時間（表定＋誤點）20 分。"""
    tt = snap["tt"]
    if not tt:
        return False
    delay = (snap["live"] or {}).get("delay", 0)
    return datetime.datetime.now(TZ) > tt["dep"] + datetime.timedelta(minutes=delay + 20)


# ---------- LINE 卡片（Q 版） ----------

def text(t, size="md", color=C_TEXT, bold=False, align="start", **kw):
    d = {"type": "text", "text": t, "size": size, "color": color, "align": align, "wrap": True}
    if bold:
        d["weight"] = "bold"
    d.update(kw)
    return d


def train_section(tr, snap, prev_delay=None, last=False):
    """合併卡中一班車的區塊。prev_delay 有值＝這班是這次更新的原因，加註上次通報的數字；
    last＝這班今天的誤點更新已達上限，加註之後不再更新。回傳 (區塊, 給通知預覽用的一句話)。"""
    tt, live = snap["tt"], snap["live"]
    kind, delay = status_of(snap)
    bg, fg = STATUS_STYLE[kind]
    frm, to = tr["from"][1], tr["to"][1]

    if kind == "stop":
        big, small = "🔴 停駛", "這班車今天停駛"
    elif kind == "err":
        big, small = "⚪ 暫時查不到資料", "下次查詢再更新"
    elif kind == "wait":
        big, small = "⚪ 尚未發車", "列車還沒出發"
    elif kind == "ok":
        big, small = "🟢 準點", ""
    elif kind == "minor":
        big, small = f"🟡 誤點 {delay} 分", ""
    else:
        big, small = f"🟠 誤點 {delay} 分", ""

    rows = [
        {"type": "box", "layout": "horizontal", "alignItems": "center", "contents": [
            {"type": "box", "layout": "vertical", "flex": 0, "backgroundColor": "#6FA8FF",
             "cornerRadius": "20px", "paddingStart": "12px", "paddingEnd": "12px",
             "paddingTop": "3px", "paddingBottom": "3px",
             "contents": [text(f"🚆 {tr['train']}", "xl", "#FFFFFF", True)]},
            text(f"{tt['type'] if tt else ''} {tt['head'] if tt else ''}", "md", C_SUB,
                 margin="md", flex=1),
        ]},
    ]
    if tt:
        rows.append(text(f"{frm} {tt['dep']:%H:%M} 開 ➜ {to} {tt['arr_to']:%H:%M}", "xl", C_TEXT,
                         True, align="center", margin="md"))

    status_box = [text(big, "xl", fg, True, align="center")]
    if small:
        status_box.append(text(small, "md", fg, align="center"))
    if tt and kind in RUNNING and delay:
        eta_dep = tt["dep"] + datetime.timedelta(minutes=delay)
        eta_to = tt["arr_to"] + datetime.timedelta(minutes=delay)
        status_box.append(text(f"預計 {eta_dep:%H:%M} 開、{eta_to:%H:%M} 到{to}", "lg", fg, True,
                               align="center"))
    if prev_delay is not None and kind in RUNNING:
        status_box.append(text(f"（上次通報：誤點 {prev_delay} 分）", "sm", C_SUB, align="center"))
    if last:
        status_box.append(text(f"今天已更新 {MAX_UPDATES} 次，之後只在停駛時通報", "sm", C_SUB,
                               align="center"))
    rows.append({"type": "box", "layout": "vertical", "margin": "md", "backgroundColor": bg,
                 "cornerRadius": "16px", "paddingAll": "10px", "spacing": "xs",
                 "contents": status_box})
    if live:
        rows.append(text(f"📍 目前位置：{live['station']} {live['status']}", "md", C_TEXT,
                         align="center", margin="sm"))
    return {"type": "box", "layout": "vertical", "contents": rows}, f"{tr['train']} {big}"


def build_message(trip, snaps, day, alerts=(), update=False, prevs=None, last=()):
    """合併卡：一趟的所有班次放同一張。prevs＝{車次: 上次通報誤點}，只放這次有變動的班；
    last＝這次推完後誤點更新達上限的車次。"""
    prevs = prevs or {}
    rows, alt_parts = [], []
    for i, tr in enumerate(trip["trains"]):
        if i:
            rows.append({"type": "separator", "margin": "lg", "color": C_LINE})
        box, alt = train_section(tr, snaps[tr["train"]], prevs.get(tr["train"]), tr["train"] in last)
        box["margin"] = "lg" if i else "none"
        rows.append(box)
        alt_parts.append(alt)
    for a in list(alerts)[:3]:
        rows.append(text(f"⚠️ {a}", "md", "#E0443E", margin="md"))

    now = datetime.datetime.now(TZ)
    title = "🚨 誤點更新" if update else "🚆 臺鐵誤點報報"
    sub = f"{trip['label']} {trip['trains'][0]['from'][1]}出發｜{day:%m/%d}（{WEEKDAYS[day.weekday()]}）"
    bubble = {
        "type": "bubble", "size": "giga",
        "styles": {"body": {"backgroundColor": C_BG}, "footer": {"backgroundColor": C_BG}},
        "header": {"type": "box", "layout": "vertical", "paddingAll": "md",
                   "backgroundColor": C_HEADER_ALERT if update else C_HEADER,
                   "contents": [text(title, "xxl", "#FFFFFF", True, align="center"),
                                text(sub, "lg", "#FFFFFF", align="center")]},
        "body": {"type": "box", "layout": "vertical", "paddingAll": "lg", "contents": rows},
        "footer": {"type": "box", "layout": "vertical", "paddingTop": "none", "contents": [
            text(f"資料來源：交通部 TDX｜{now:%H:%M} 查詢 🐾", "sm", "#B8A89E", align="center")]},
    }
    alt = f"{title}｜" + "；".join(alt_parts)
    return {"type": "flex", "altText": alt[:400], "contents": bubble}


def send(message):
    log(message["altText"])
    dry = os.getenv("DRY_RUN") == "1"
    body = json.dumps({"messages": [message]}).encode("utf-8")
    req = urllib.request.Request(
        LINE_VALIDATE_URL if dry else LINE_BROADCAST_URL, data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {os.environ['LINE_CHANNEL_ACCESS_TOKEN']}"})
    try:
        http_json(req, retries=1)
    except urllib.error.HTTPError as e:
        log(f"LINE 回覆錯誤：{e.read().decode('utf-8', 'replace')}")
        raise
    log("（DRY_RUN：LINE 檢查卡片格式通過，沒有送出）" if dry else "已發送給所有 LINE 好友")


# ---------- 主流程 ----------

def change_alert(delay):
    """依目前誤點決定門檻：未滿 10 分差 2 分、10～29 分差 5 分、30 分以上差 10 分。"""
    for below, step in CHANGE_STEPS:
        if delay < below:
            return step
    return CHANGE_ALERT_MAX


def need_update(prev_kind, prev_delay, kind, delay):
    """停駛一定推；行駛中則誤點分鐘數與上一則推出的數字相差達分段門檻才推（2026-12-21 使用者訂）。"""
    if kind == "stop":
        return prev_kind != "stop"
    if kind not in RUNNING:
        return False
    return abs(delay - (prev_delay or 0)) >= change_alert(delay)


def give_up(reason):
    """放棄不送，把原因寫進執行紀錄（::warning:: 會顯示在 GitHub 執行頁面最上面）。"""
    print(f"::warning::放棄不送：{reason}", flush=True)


def main():
    now = datetime.datetime.now(TZ)
    test = os.getenv("TEST") == "1"
    # 排程一律回程；去程 4152 只有手動測試才能選，不再依現在時間猜（12/29 曾因此誤推 4152）
    trip = TRIPS[(os.getenv("TRIP") or "pm") if test else "pm"]
    trains = trip["trains"]
    if test:
        day = now.date()
    elif os.getenv("PLAN_DATE"):
        day = datetime.date.fromisoformat(os.environ["PLAN_DATE"])  # 排程原本屬於的那一天，不看實際啟動時間
    else:
        give_up("不知道這次排程屬於哪一天（缺 PLAN_DATE）")
        return
    log(f"{trip['label']} {'、'.join(tr['train'] for tr in trains)}（{'測試' if test else '正式'}）")

    if not test:
        h, m = trip["send"]
        target = datetime.datetime(day.year, day.month, day.day, h, m, tzinfo=TZ)
        if now > target:
            give_up(f"這是 {target:%m/%d %H:%M} 的排程，GitHub 延遲到 {now:%m/%d %H:%M} 才啟動，已超過推送時間")
            return

    workday = is_workday(day)
    if not test and not workday:
        log("今天不是上班日，不推送")
        return

    if not test:
        wait = (target - datetime.datetime.now(TZ)).total_seconds()
        if wait > 0:
            log(f"等待 {int(wait)} 秒，到 {target:%H:%M} 再發送")
            time.sleep(wait)

    tdx = TDX()
    snaps = {tr["train"]: snapshot(tdx, tr, day) for tr in trains}
    alerts = get_alerts(tdx)
    done = {tr["train"]: False for tr in trains}  # 這班已不用再盯
    if not test:
        for tr in trains:
            s = snaps[tr["train"]]
            if s["tt"] and (left_boarding(s, tr) or too_late(s)):
                done[tr["train"]] = True
                log(f"{tr['train']} 已從上車站開出，不再盯這班")
        if all(done.values()):
            log("列車都已從上車站開出，不再推送")
            return

    fake = os.getenv("FAKE_DELAY", "")
    if test and fake.isdigit():
        # 測試用：第一班模擬誤點，檢查合併卡與誤點更新卡的格式
        first = trains[0]
        s = snaps[first["train"]]
        if s["tt"]:
            s["live"] = {"delay": int(fake), "station_id": first["from"][0],
                         "station": first["from"][1], "status": "進站中"}
        send(build_message(trip, snaps, day, alerts))
        send(build_message(trip, snaps, day, update=True, prevs={first["train"]: 0}))
        return
    if not test:  # 送出前最後一道檢查：只有當天 17:30 起 1 分鐘內可以送定時報
        now = datetime.datetime.now(TZ)
        if not target <= now <= target + datetime.timedelta(seconds=SEND_GRACE_SECONDS):
            give_up(f"現在 {now:%m/%d %H:%M:%S}，已不在 {target:%m/%d %H:%M} 起 {SEND_GRACE_SECONDS} 秒內，不補送；原因請看上面的請求失敗紀錄")
            return
    send(build_message(trip, snaps, day, alerts))
    if test:
        return

    # 盯車：每班各自盯到從上車站開出（已上車）為止，全部結束才停
    prev = {t: status_of(s) for t, s in snaps.items()}  # 各班「上一則推出的」(種類, 誤點)
    count = {t: 0 for t in snaps}  # 各班今天已因誤點推幾張更新卡
    for t, (k, _) in prev.items():
        if k == "stop":
            done[t] = True
    deadline = target + datetime.timedelta(hours=MAX_MONITOR_HOURS)
    while not all(done.values()) and datetime.datetime.now(TZ) < deadline:
        time.sleep(POLL_SECONDS)
        changed = {}  # 這次要推更新的班：{車次: 上次通報誤點}
        last = set()  # 這次推完就達上限的班
        for tr in trains:
            t = tr["train"]
            if done[t]:
                continue
            s = snapshot(tdx, tr, day)
            if s.get("error"):
                continue  # 查詢失敗，保留上一次的資料，下一輪再試
            snaps[t] = s
            kind, delay = status_of(s)
            log(f"{t} 狀態 {kind} 誤點 {delay} 位置 {s['live']}")
            pk, pd = prev[t]
            if need_update(pk, pd, kind, delay) and (kind == "stop" or count[t] < MAX_UPDATES):
                changed[t] = pd
                prev[t] = (kind, delay)
                if kind != "stop":
                    count[t] += 1
                    if count[t] == MAX_UPDATES:
                        last.add(t)
                        log(f"{t} 今天誤點更新已達 {MAX_UPDATES} 次，之後只在停駛時通報")
            elif kind in RUNNING and pk in ("wait", "err"):
                prev[t] = (kind, pd)  # 發車了但沒達通報門檻，不推，只更新狀態
            if kind == "stop":
                done[t] = True
                log(f"{t} 停駛，結束盯這班")
            elif left_boarding(s, tr):
                done[t] = True
                log(f"{t} 已從上車站開出（已上車），結束盯這班")
            elif s["tt"] and kind == "ok" and datetime.datetime.now(TZ) >= s["tt"]["dep"]:
                done[t] = True
                log(f"{t} 準點且已到表定開車時間，結束盯這班")
            elif too_late(s):
                done[t] = True
                log(f"{t} 已超過預計開車時間 20 分，結束盯這班")
        if changed:
            if datetime.datetime.now(TZ) > deadline:
                give_up("已超過盯車最久時間，誤點更新不送")
                break
            send(build_message(trip, snaps, day, update=True, prevs=changed, last=last))
    log("各班都已結束盯車" if all(done.values()) else "已達盯車最久時間，結束")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        log(f"執行失敗：{e}")
        sys.exit(1)
