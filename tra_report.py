"""臺鐵誤點報報：查交通部 TDX 的臺鐵即時誤點，以 LINE 卡片（Flex Message）推給所有好友。

班次（台灣時間，只在人事行政總處辦公日曆的「上班日」推；週末、國定假日不推，補班日要推）：
  回程 17:30 推 4191（臺北→鶯歌）
  （去程 4152 已於 2026-12-02 取消自動排程，設定保留，手動測試仍可選 am）
定時報推出後，每 3 分鐘查一次。以下情況再推「誤點更新」卡（不設每日上限）：
  1. 誤點分鐘數比「上一則推出的數字」多或少 2 分以上
  2. 停駛
何時停止盯車：準點時到表定開車時間就停；誤點時盯到列車從上車站開出（使用者已上車）為止。

需要的環境變數：
  TDX_CLIENT_ID、TDX_CLIENT_SECRET   交通部 TDX 金鑰
  LINE_CHANNEL_ACCESS_TOKEN           LINE 機器人金鑰（傳給所有好友）
選用（手動測試用）：
  TRIP=am / pm      指定去程或回程（預設依現在時間：中午前去程、中午後回程）
  TEST=1            測試：不等時間、不看是否上班日、只推一張不盯車
  DRY_RUN=1         只印出內容，不推 LINE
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

TRIPS = {
    "am": {"label": "去程", "train": "4152", "from": ("1070", "鶯歌"), "to": ("1000", "臺北"),
           "send": (6, 45)},
    "pm": {"label": "回程", "train": "4191", "from": ("1000", "臺北"), "to": ("1070", "鶯歌"),
           "send": (17, 30)},
}
DELAY_ALERT = 5          # 誤點達此分鐘數，卡片顯示橘色
CHANGE_ALERT = 2         # 誤點分鐘數與上一則推出的數字相差達此分鐘數，就推更新卡
POLL_SECONDS = 180       # 盯車間隔（3 分鐘）
MAX_MONITOR_HOURS = 3    # 盯車最久時間（保險）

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
STATUS_STYLE = {  # 狀態：(底色, 字色)
    "ok": ("#E3F6EA", "#2E9E5B"),
    "minor": ("#FFF8D6", "#B8860B"),  # 誤點 1～4 分：黃色
    "late": ("#FFF0DC", "#E8841A"),
    "stop": ("#FFE3E3", "#E0443E"),
    "wait": ("#EEF0F4", "#6B7280"),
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


def get_timetable(tdx, trip, day):
    """今日時刻表：回傳上下車站表定時間、車種、停駛與否。"""
    data = tdx.get(f"/v3/Rail/TRA/DailyTrainTimetable/Today/TrainNo/{trip['train']}")
    tables = data.get("TrainTimetables", [])
    if not tables:
        return None
    info, stops = tables[0]["TrainInfo"], tables[0]["StopTimes"]
    by_id = {s["StationID"]: s for s in stops}
    f, t = by_id.get(trip["from"][0]), by_id.get(trip["to"][0])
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


def get_live(tdx, trip):
    """列車即時位置與誤點；列車還沒開或已收班時回傳 None。"""
    data = tdx.get(f"/v3/Rail/TRA/TrainLiveBoard/TrainNo/{trip['train']}")
    boards = data.get("TrainLiveBoards", [])
    if not boards:
        return None
    # TDX 有時同一車次回傳多筆（同站同時間、誤點分鐘不同），取誤點最多的那筆，寧可報多不要報少
    if len(boards) > 1:
        log("同車次有多筆即時資料：" + "、".join(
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


def snapshot(tdx, trip, day, with_alerts=False):
    tt = get_timetable(tdx, trip, day)
    live = get_live(tdx, trip) if tt and not tt["suspended"] else None
    return {"tt": tt, "live": live, "alerts": get_alerts(tdx) if with_alerts else []}


def status_of(snap):
    """回傳 (種類, 誤點分鐘)。種類：stop 停駛 / wait 尚未發車 / ok 準點（0 分）/
    minor 小誤點（1～4 分，黃色）/ late 誤點（5 分以上，橘色）。"""
    tt, live = snap["tt"], snap["live"]
    if tt is None or tt["suspended"]:
        return "stop", None
    if live is None:
        return "wait", 0
    d = live["delay"]
    return ("late" if d >= DELAY_ALERT else "minor" if d > 0 else "ok"), d


def left_boarding(snap, trip):
    """列車已從上車站開出（上車站顯示已離站，或已在上車站之後的車站）＝使用者已上車。"""
    tt, live = snap["tt"], snap["live"]
    if not tt or not live or live["station_id"] not in tt["seq"]:
        return False
    here, board = tt["seq"][live["station_id"]], tt["seq"][trip["from"][0]]
    return here > board or (here == board and live["status"] == "已離站")


# ---------- LINE 卡片（Q 版） ----------

def text(t, size="md", color=C_TEXT, bold=False, align="start", **kw):
    d = {"type": "text", "text": t, "size": size, "color": color, "align": align, "wrap": True}
    if bold:
        d["weight"] = "bold"
    d.update(kw)
    return d


def build_message(trip, snap, day, update=False, prev_delay=None):
    tt, live = snap["tt"], snap["live"]
    kind, delay = status_of(snap)
    bg, fg = STATUS_STYLE[kind]
    frm, to = trip["from"][1], trip["to"][1]

    if kind == "stop":
        big, small = "🔴 停駛", "這班車今天停駛，請改搭其他班次"
    elif kind == "wait":
        big, small = "⚪ 尚未發車", "列車還沒出發，目前沒有誤點通報"
    elif kind == "ok":
        big, small = "🟢 準點", "目前沒有誤點"
    elif kind == "minor":
        big, small = f"🟡 誤點 {delay} 分", ""
    else:
        big, small = f"🟠 誤點 {delay} 分", ""

    rows = [
        {"type": "box", "layout": "horizontal", "alignItems": "center", "contents": [
            {"type": "box", "layout": "vertical", "flex": 0, "backgroundColor": "#6FA8FF",
             "cornerRadius": "20px", "paddingStart": "12px", "paddingEnd": "12px",
             "paddingTop": "3px", "paddingBottom": "3px",
             "contents": [text(f"🚆 {trip['train']}", "xl", "#FFFFFF", True)]},
            text(f"{tt['type'] if tt else ''} {tt['head'] if tt else ''}", "md", C_SUB,
                 margin="md", flex=1),
        ]},
    ]
    if tt:
        rows.append({"type": "box", "layout": "horizontal", "margin": "md", "contents": [
            {"type": "box", "layout": "vertical", "flex": 1, "contents": [
                text(frm, "lg", C_SUB, align="center"),
                text(f"{tt['arr_from']:%H:%M}", "3xl", C_TEXT, True, align="center")]},
            text("➜", "xxl", C_SUB, align="center", flex=0, gravity="center"),
            {"type": "box", "layout": "vertical", "flex": 1, "contents": [
                text(to, "lg", C_SUB, align="center"),
                text(f"{tt['arr_to']:%H:%M}", "3xl", C_TEXT, True, align="center")]},
        ]})
        rows.append(text("（表定到站時間）", "sm", C_SUB, align="center"))

    status_box = [text(big, "xxl", fg, True, align="center")]
    if small:
        status_box.append(text(small, "md", fg, align="center"))
    if tt and kind in RUNNING and delay:
        eta_from = tt["arr_from"] + datetime.timedelta(minutes=delay)
        eta_to = tt["arr_to"] + datetime.timedelta(minutes=delay)
        status_box.append(text(f"預計 {eta_from:%H:%M} 到{frm}", "lg", fg, True, align="center"))
        status_box.append(text(f"預計 {eta_to:%H:%M} 到{to}", "lg", fg, True, align="center"))
    if update and prev_delay is not None and kind in RUNNING:
        status_box.append(text(f"（上次通報：誤點 {prev_delay} 分）", "sm", C_SUB, align="center"))
    rows.append({"type": "box", "layout": "vertical", "margin": "lg", "backgroundColor": bg,
                 "cornerRadius": "16px", "paddingAll": "12px", "spacing": "xs",
                 "contents": status_box})
    if live:
        rows.append(text(f"📍 目前位置：{live['station']} {live['status']}", "lg", C_TEXT,
                         align="center", margin="md"))
    for a in snap["alerts"][:3]:
        rows.append(text(f"⚠️ {a}", "md", "#E0443E", margin="sm"))

    now = datetime.datetime.now(TZ)
    title = "🚨 誤點更新" if update else "🚆 臺鐵誤點報報"
    sub = f"{trip['label']} {frm}→{to}｜{day:%m/%d}（{WEEKDAYS[day.weekday()]}）"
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
    alt = f"{title} {trip['train']} {frm}→{to}：{big}"
    if tt and kind in RUNNING and delay:
        alt += f"，預計 {tt['arr_from'] + datetime.timedelta(minutes=delay):%H:%M} 到{frm}"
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

def need_update(prev_kind, prev_delay, kind, delay):
    """停駛一定推；行駛中則誤點分鐘數與上一則推出的數字相差 2 分以上才推（2026-12-02 使用者訂）。"""
    if kind == "stop":
        return prev_kind != "stop"
    if kind not in RUNNING:
        return False
    return abs(delay - (prev_delay or 0)) >= CHANGE_ALERT


def main():
    now = datetime.datetime.now(TZ)
    day = now.date()
    trip_key = os.getenv("TRIP") or ("am" if now.hour < 12 else "pm")
    trip = TRIPS[trip_key]
    test = os.getenv("TEST") == "1"
    log(f"{trip['label']} {trip['train']}（{'測試' if test else '正式'}）")

    workday = is_workday(day)
    if not test and not workday:
        log("今天不是上班日，不推送")
        return

    if not test:
        h, m = trip["send"]
        target = now.replace(hour=h, minute=m, second=0, microsecond=0)
        wait = (target - now).total_seconds()
        if wait > 0:
            log(f"等待 {int(wait)} 秒，到 {target:%H:%M} 再發送")
            time.sleep(wait)

    tdx = TDX()
    snap = snapshot(tdx, trip, day, with_alerts=True)
    if snap["tt"] is None:
        log("今日時刻表查不到這班車（或沒停靠上下車站），以停駛通報")
    elif not test and (left_boarding(snap, trip) or datetime.datetime.now(TZ) > snap["tt"]["dep"]
                       + datetime.timedelta(minutes=(snap["live"] or {}).get("delay", 0) + 20)):
        log("GitHub 延遲太久，列車已從上車站開出，不再推送")
        return
    fake = os.getenv("FAKE_DELAY", "")
    if test and fake.isdigit() and snap["tt"]:
        # 測試用：模擬列車誤點，檢查誤點卡與誤點更新卡的格式
        snap["live"] = {"delay": int(fake), "station_id": trip["from"][0],
                        "station": trip["from"][1], "status": "進站中"}
        send(build_message(trip, snap, day))
        send(build_message(trip, snap, day, update=True, prev_delay=0))
        return
    send(build_message(trip, snap, day))
    if test:
        return

    # 盯車：列車從上車站開出（已上車）為止
    prev_kind, prev_delay = status_of(snap)
    deadline = datetime.datetime.now(TZ) + datetime.timedelta(hours=MAX_MONITOR_HOURS)
    while prev_kind != "stop" and datetime.datetime.now(TZ) < deadline:
        time.sleep(POLL_SECONDS)
        try:
            snap = snapshot(tdx, trip, day)
        except Exception as e:  # noqa: BLE001
            log(f"查詢失敗，下一輪再試：{e}")
            continue
        kind, delay = status_of(snap)
        log(f"狀態 {kind} 誤點 {delay} 位置 {snap['live']}")
        if need_update(prev_kind, prev_delay, kind, delay):
            send(build_message(trip, snap, day, update=True, prev_delay=prev_delay))
            prev_kind, prev_delay = kind, delay
        elif kind in RUNNING and prev_kind == "wait":
            prev_kind = kind  # 發車了但沒達通報門檻，不推，只更新狀態
        if left_boarding(snap, trip):
            log("列車已從上車站開出（已上車），結束盯車")
            break
        tt = snap["tt"]
        if tt and kind == "ok" and datetime.datetime.now(TZ) >= tt["dep"]:
            log("準點且已到表定開車時間，結束盯車")
            break
        if tt and datetime.datetime.now(TZ) > tt["dep"] + datetime.timedelta(minutes=(delay or 0) + 20):
            log("已超過預計開車時間 20 分，結束盯車")
            break


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        log(f"執行失敗：{e}")
        sys.exit(1)
