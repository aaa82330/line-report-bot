"""天氣日報：抓中央氣象署 36 小時天氣預報，以 LINE 卡片（Flex Message）推播。
Q 版版面：臺北市、桃園市左右並排，只列明日白天／明日晚上兩個時段（時間依氣象署資料），附可愛小叮嚀。
每天台灣時間 20:00 發送，含國定假日與休假日。啟動時已超過 20:00 就放棄不送（2026-12-30 使用者訂，凌晨絕不推）。

需要的環境變數：
  CWA_API_KEY                中央氣象署開放資料授權碼
  LINE_CHANNEL_ACCESS_TOKEN  LINE Messaging API 的 Channel access token
  （會傳給所有加這個 LINE 機器人為好友的人）
  PLAN_DATE=2026-12-30       這次排程原本屬於哪一天（台灣日期，由 weather.yml 算好傳入）；排程沒有這個值就不送
  SKIP_WAIT=1                （選用）不等到 20:00，立即發送，手動測試用
"""

import datetime
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

TZ = datetime.timezone(datetime.timedelta(hours=8))  # 台灣時間（氣象署使用的時區）
CITIES = ["臺北市", "桃園市"]
SEND_HOUR, SEND_MINUTE = 20, 0
SEND_GRACE_SECONDS = 60  # 20:00 起最多花 1 分鐘抓資料、重試；超過就放棄不送、不補送（2026-12-30 使用者訂）
CWA_URL = "https://opendata.cwa.gov.tw/api/v1/rest/datastore/F-C0032-001"
LINE_BROADCAST_URL = "https://api.line.me/v2/bot/message/broadcast"  # 傳給所有好友
LINE_VALIDATE_URL = "https://api.line.me/v2/bot/message/validate/broadcast"  # 只檢查格式，不送出
TITLE_CITY = "桃園市"  # 標題天氣圖案以這個城市為準
WEEKDAYS = "一二三四五六日"
UMBRELLA_POP = 50  # 明日白天或明日晚上降雨機率達此值就提醒帶傘
# LINE 重試編號（X-Line-Retry-Key）：同一天用同一個編號，GitHub 觸發幾次 LINE 都只送一次（2026-12-21 加）
# 這是固定的命名空間，用來把「天氣-日期」換算成編號；不要改，改了當天會失去防重複效果
RETRY_NAMESPACE = uuid.UUID("6f1c2b7e-3a54-4d2e-9b1a-8c0e5f7d2a31")

# Q 版卡片配色（粉嫩馬卡龍色系）
C_BG = "#FFF8EC"         # 卡片底色：奶油黃
C_HEADER = "#FF9F6B"     # 標題列：蜜桃橘
C_TEXT = "#4A3B35"       # 主要文字：可可棕
C_SUB = "#9C8579"
C_RAIN = "#3D8BFD"
# 每個城市一組顏色：(欄位底色, 城市名稱膠囊色, 吉祥物)
CITY_STYLE = {
    "臺北市": ("#E4F1FF", "#6FA8FF", "🏙️"),
    "桃園市": ("#FFE6EE", "#FF85A8", "🍑"),
}
DEFAULT_CITY_STYLE = ("#EAF7EA", "#6CC58A", "🏡")


# ---------- 共用 ----------

def http_json(req, retries=3):
    for attempt in range(1, retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            print(f"第 {attempt} 次請求失敗：{e}", file=sys.stderr)
            if attempt == retries:
                raise
            time.sleep(10 * attempt)


def give_up(reason):
    """放棄不送，把原因寫進執行紀錄（::warning:: 會顯示在 GitHub 執行頁面最上面）。"""
    print(f"::warning::放棄不送：{reason}")


def send_target():
    """這次排程該送出的時間：原本屬於的那一天 20:00。不看實際啟動時間是哪一天。"""
    plan = datetime.date.fromisoformat(os.environ["PLAN_DATE"])
    return datetime.datetime(plan.year, plan.month, plan.day, SEND_HOUR, SEND_MINUTE, tzinfo=TZ)


def wait_until_send_time():
    """提早觸發，在這裡等到 20:00。回傳 False＝啟動時已超過 20:00，放棄不送。"""
    if os.getenv("SKIP_WAIT") == "1":
        return True
    if not os.getenv("PLAN_DATE"):
        give_up("不知道這次排程屬於哪一天（缺 PLAN_DATE）")
        return False
    now = datetime.datetime.now(TZ)
    target = send_target()
    delay = (target - now).total_seconds()
    if delay < 0:
        give_up(f"這是 {target:%m/%d %H:%M} 的排程，GitHub 延遲到 {now:%m/%d %H:%M} 才啟動，已超過推送時間")
        return False
    print(f"等待 {int(delay)} 秒，到 {target:%m/%d %H:%M} 再發送")
    time.sleep(delay)
    return True


def in_send_window():
    """送出前最後一道檢查：只有當天 20:00 起 1 分鐘內可以送（手動測試不受限）。"""
    if os.getenv("SKIP_WAIT") == "1":
        return True
    now = datetime.datetime.now(TZ)
    target = send_target()
    if target <= now <= target + datetime.timedelta(seconds=SEND_GRACE_SECONDS):
        return True
    give_up(f"現在 {now:%m/%d %H:%M:%S}，已不在 {target:%m/%d %H:%M} 起 {SEND_GRACE_SECONDS} 秒內，不補送；原因請看上面的請求失敗紀錄")
    return False


# ---------- 天氣資料 ----------

def fetch_forecast(api_key):
    query = urllib.parse.urlencode({"Authorization": api_key, "format": "JSON"})
    data = http_json(urllib.request.Request(f"{CWA_URL}?{query}"))
    if data.get("success") != "true":
        raise RuntimeError(f"氣象署 API 回傳失敗：{data}")
    return {loc["locationName"]: loc for loc in data["records"]["location"]}


def cwa_time(text):
    """氣象署資料的時間字串（台灣時間）。"""
    return datetime.datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)


def parse_tomorrow(loc, tomorrow):
    """依氣象署預報的時段時間，取出明天開始的時段（明日白天、明日晚上）。"""
    el = {e["elementName"]: e["time"] for e in loc["weatherElement"]}
    periods = []
    for i, slot in enumerate(el["Wx"]):
        start, end = cwa_time(slot["startTime"]), cwa_time(slot["endTime"])
        if start.date() != tomorrow:
            continue
        night = not (6 <= start.hour < 18)
        periods.append({
            "label": "明日晚上" if night else "明日白天",
            "time": f"{start:%H:%M}～{end:%H:%M}",
            "wx": slot["parameter"]["parameterName"],
            "night": night,
            "pop": int(el["PoP"][i]["parameter"]["parameterName"]),
            "min": el["MinT"][i]["parameter"]["parameterName"],
            "max": el["MaxT"][i]["parameter"]["parameterName"],
        })
    return periods[:2]


# ---------- LINE 卡片（Q 版） ----------

def wx_emoji(wx, night):
    """依天氣描述挑一個可愛的表情符號。"""
    if "雪" in wx:
        return "☃️"
    if "雷" in wx:
        return "⛈️"
    if "雨" in wx:
        return "🌦️" if "晴" in wx and not night else "🌧️"
    if "霧" in wx:
        return "🌫️"
    if wx.startswith("晴"):
        if "雲" in wx:
            return "🌤️" if not night else "🌙"
        return "☀️" if not night else "🌙"
    if "晴" in wx:
        return "⛅" if not night else "☁️"
    if "陰" in wx:
        return "☁️"
    return "⛅" if not night else "☁️"


def cute_tip(periods):
    """依明天的天氣給一句可愛的小叮嚀。"""
    pop = max(p["pop"] for p in periods)
    low = min(int(p["min"]) for p in periods)
    high = max(int(p["max"]) for p in periods)
    if pop >= UMBRELLA_POP:
        return "☂️ 記得帶傘喔！"
    if low <= 15:
        return "🧣 好冷！穿暖一點"
    if low <= 19:
        return "🧥 有點涼，帶件外套"
    if high >= 33:
        return "🥵 好熱！多喝水"
    if pop >= 30:
        return "🌂 可能下雨，備把傘"
    return "😊 天氣不錯，出門愉快"


def period_card(p):
    """一個時段的小卡：時段、大表情、天氣、溫度、降雨機率。"""
    return {
        "type": "box", "layout": "horizontal", "backgroundColor": "#FFFFFF",
        "cornerRadius": "14px", "paddingAll": "8px", "spacing": "sm", "alignItems": "center",
        "contents": [
            {"type": "text", "text": wx_emoji(p["wx"], p["night"]), "size": "3xl",
             "flex": 0, "gravity": "center"},
            {"type": "box", "layout": "vertical", "flex": 1, "spacing": "none", "contents": [
                {"type": "text", "text": p["label"], "size": "md", "weight": "bold", "color": C_TEXT},
                {"type": "text", "text": p["time"], "size": "xs", "color": C_SUB},
                {"type": "text", "text": f"{p['min']}~{p['max']}°", "size": "xxl",
                 "weight": "bold", "color": C_TEXT},
                {"type": "text", "text": p["wx"], "size": "sm", "color": C_SUB,
                 "wrap": True, "maxLines": 3},
                {"type": "text", "text": f"💧 {p['pop']}%", "size": "lg", "weight": "bold",
                 "color": C_RAIN},
            ]},
        ],
    }


def city_column(name, periods):
    """一個城市一欄：城市膠囊標題、兩個時段小卡、小叮嚀。"""
    bg, accent, mascot = CITY_STYLE.get(name, DEFAULT_CITY_STYLE)
    contents = [
        {"type": "box", "layout": "vertical", "backgroundColor": accent, "cornerRadius": "20px",
         "paddingTop": "4px", "paddingBottom": "4px",
         "contents": [{"type": "text", "text": f"{mascot} {name}", "size": "xl", "weight": "bold",
                       "color": "#FFFFFF", "align": "center"}]},
    ]
    if periods:
        contents += [period_card(p) for p in periods]
        contents.append({"type": "text", "text": cute_tip(periods), "size": "md", "weight": "bold",
                         "color": accent, "align": "center", "wrap": True})
    else:
        contents.append({"type": "text", "text": "查無資料 🥲", "size": "sm",
                         "color": C_SUB, "align": "center"})
    return {
        "type": "box", "layout": "vertical", "flex": 1, "spacing": "sm",
        "backgroundColor": bg, "cornerRadius": "18px", "paddingAll": "8px",
        "contents": contents,
    }


def title_icons(periods):
    """標題右邊的天氣圖案，以桃園市為準：白天 →（午後）→ 晚上。
    天氣相同就合併成一個（用白天的圖案，所以整天晴只有一個太陽）；
    不同就用 ➜ 連起來，晚上晴天顯示月亮。"""
    seq = []  # (天氣種類, 顯示圖案)；種類一律用白天圖案比較，避免晴天晚上被當成不同天氣
    for p in periods:
        parts = [p["wx"]]
        if not p["night"] and "午後" in p["wx"]:  # 例如「多雲午後短暫雷陣雨」拆成兩段
            i = p["wx"].index("午後")
            parts = [s for s in (p["wx"][:i], p["wx"][i:]) if s]
        for wx in parts:
            kind = wx_emoji(wx, False)
            if not seq or seq[-1][0] != kind:
                seq.append((kind, wx_emoji(wx, p["night"])))
    if len(seq) == 1:
        return seq[0][0]
    return " ➜ ".join(icon for _, icon in seq) or "☀️"


def build_message(forecast):
    now = datetime.datetime.now(TZ)
    tomorrow = now.date() + datetime.timedelta(days=1)
    date_text = f"明日 {tomorrow:%m/%d}（{WEEKDAYS[tomorrow.weekday()]}）"
    icons = "☀️"
    if TITLE_CITY in forecast:
        icons = title_icons(parse_tomorrow(forecast[TITLE_CITY], tomorrow)) or "☀️"

    columns, alt_parts = [], []
    for city in CITIES:
        periods = parse_tomorrow(forecast[city], tomorrow) if city in forecast else []
        columns.append(city_column(city, periods))
        if periods:
            alt_parts.append(f"{city} " + " ".join(
                f"{p['label']}{p['wx']} {p['min']}-{p['max']}°C 降雨{p['pop']}%" for p in periods))

    bubble = {
        "type": "bubble", "size": "giga",
        "styles": {"body": {"backgroundColor": C_BG}, "footer": {"backgroundColor": C_BG}},
        "header": {
            "type": "box", "layout": "vertical", "backgroundColor": C_HEADER,
            "paddingAll": "md", "spacing": "none",
            "contents": [
                {"type": "text", "text": f"🌈 明日天氣報報 {icons}", "color": "#FFFFFF",
                 "weight": "bold", "size": "xxl", "align": "center", "wrap": True},
                {"type": "text", "text": date_text, "color": "#FFF1E6", "size": "lg", "align": "center"},
            ],
        },
        "body": {"type": "box", "layout": "horizontal", "spacing": "sm", "paddingAll": "md",
                 "contents": columns},
        "footer": {
            "type": "box", "layout": "vertical", "paddingTop": "none",
            "contents": [{"type": "text", "text": "資料來源：中央氣象署（台灣時間）🐾", "size": "sm",
                          "color": "#B8A89E", "align": "center"}],
        },
    }
    alt_text = f"🌈 天氣日報 {icons} {date_text}｜" + "｜".join(alt_parts)
    return {"type": "flex", "altText": alt_text[:400], "contents": bubble}


def retry_key():
    """排程：同一個排程日期固定同一個編號（防重複）。手動測試：每次隨機，才不會被當天的排程擋掉。"""
    if os.getenv("SKIP_WAIT") == "1":
        return str(uuid.uuid4())
    return str(uuid.uuid5(RETRY_NAMESPACE, f"weather-{os.environ['PLAN_DATE']}"))


def broadcast_line(token, message, dry=False):
    """dry=True 時只請 LINE 檢查卡片格式，不送出、不佔額度。
    回傳 True＝已送出；False＝重試時已超過推送時間，放棄。
    第一次送就被 LINE 以「編號已用過」（409）擋下＝今晚這則沒送出，標成失敗（2026-12-31 加；12/30 發生過卻顯示成功）。"""
    body = json.dumps({"messages": [message]}).encode("utf-8")
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
    if not dry:  # LINE 的格式檢查不支援重試編號，只在真的送出時加
        headers["X-Line-Retry-Key"] = retry_key()
    req = urllib.request.Request(
        LINE_VALIDATE_URL if dry else LINE_BROADCAST_URL, data=body, method="POST", headers=headers)
    for attempt in (1, 2):  # 失敗重試 1 次；重試帶同一個編號，LINE 已收過就不會重送
        if attempt == 2 and not dry and not in_send_window():
            return False  # 重試時已超過 1 分鐘，不補送
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                resp.read()
            return True
        except urllib.error.HTTPError as e:
            if e.code == 409:
                if attempt == 2:  # 第一次其實 LINE 已收到，只是回覆沒傳回來
                    print("LINE 回覆：第一次送出時已收到，不再重送")
                    return True
                print("::error::天氣報報沒有送出：LINE 說今天的防重複編號已經用過，把這次擋下了。"
                      "請查今天稍早是哪一次執行用掉編號")
                sys.exit(1)
            print(f"第 {attempt} 次請求失敗：{e} {e.read().decode('utf-8', 'replace')}", file=sys.stderr)
            if attempt == 2:
                raise
        except Exception as e:  # noqa: BLE001
            print(f"第 {attempt} 次請求失敗：{e}", file=sys.stderr)
            if attempt == 2:
                raise
        time.sleep(10)


def main():
    api_key = os.environ["CWA_API_KEY"]
    token = os.environ["LINE_CHANNEL_ACCESS_TOKEN"]

    # 每天都發送（含國定假日、休假日）
    dry = os.getenv("DRY_RUN") == "1"
    if dry:  # 測試：印出各種天氣組合的標題圖案，確認判斷正確
        samples = [("晴", "晴"), ("陰短暫雨", "陰短暫雨"), ("晴", "多雲短暫雨"), ("陰短暫雨", "晴"),
                   ("多雲", "晴"), ("多雲午後短暫雷陣雨", "晴"), ("多雲", "多雲"), ("晴時多雲", "晴時多雲")]
        for day_wx, night_wx in samples:
            ps = [{"wx": day_wx, "night": False}, {"wx": night_wx, "night": True}]
            print(f"白天「{day_wx}」晚上「{night_wx}」→ {title_icons(ps)}")
    elif not wait_until_send_time():
        return
    message = build_message(fetch_forecast(api_key))
    print(message["altText"])
    if not dry and not in_send_window():
        return
    sent = broadcast_line(token, message, dry)
    if dry:
        print("（只檢查：LINE 卡片格式通過，沒有送出）")
    elif sent:
        print("已發送給所有 LINE 好友")


if __name__ == "__main__":
    main()
