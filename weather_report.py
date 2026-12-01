"""天氣日報：抓中央氣象署 36 小時天氣預報，以 LINE 卡片（Flex Message）推播。
Q 版版面：臺北市、桃園市左右並排，只列明日白天／明日晚上兩個時段（時間依氣象署資料），附可愛小叮嚀。
每天台灣時間 20:00 發送，含國定假日與休假日。

需要的環境變數：
  CWA_API_KEY                中央氣象署開放資料授權碼
  LINE_CHANNEL_ACCESS_TOKEN  LINE Messaging API 的 Channel access token
  （會傳給所有加這個 LINE 機器人為好友的人）
  SKIP_WAIT=1                （選用）不等到 20:00，立即發送，手動測試用
"""

import datetime
import json
import os
import sys
import time
import urllib.parse
import urllib.request

TZ = datetime.timezone(datetime.timedelta(hours=8))  # 台灣時間（氣象署使用的時區）
CITIES = ["臺北市", "桃園市"]
SEND_HOUR, SEND_MINUTE = 20, 0
CWA_URL = "https://opendata.cwa.gov.tw/api/v1/rest/datastore/F-C0032-001"
LINE_BROADCAST_URL = "https://api.line.me/v2/bot/message/broadcast"  # 傳給所有好友
WEEKDAYS = "一二三四五六日"
UMBRELLA_POP = 50  # 明日白天或明日晚上降雨機率達此值就提醒帶傘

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


def wait_until_send_time():
    """GitHub Actions 排程常會延遲，所以提早觸發，再在這裡等到 20:00 才發。"""
    if os.getenv("SKIP_WAIT") == "1":
        return
    now = datetime.datetime.now(TZ)
    target = now.replace(hour=SEND_HOUR, minute=SEND_MINUTE, second=0, microsecond=0)
    delay = (target - now).total_seconds()
    if 0 < delay <= 3 * 3600:
        print(f"等待 {int(delay)} 秒，到 {target:%H:%M} 再發送")
        time.sleep(delay)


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


def build_message(forecast):
    now = datetime.datetime.now(TZ)
    tomorrow = now.date() + datetime.timedelta(days=1)
    date_text = f"明日 {tomorrow:%m/%d}（{WEEKDAYS[tomorrow.weekday()]}）"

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
                {"type": "text", "text": "🌈 明日天氣報報 ☀️", "color": "#FFFFFF",
                 "weight": "bold", "size": "xxl", "align": "center"},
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
    alt_text = f"🌈 天氣日報 {date_text}｜" + "｜".join(alt_parts)
    return {"type": "flex", "altText": alt_text[:400], "contents": bubble}


def broadcast_line(token, message):
    body = json.dumps({"messages": [message]}).encode("utf-8")
    req = urllib.request.Request(
        LINE_BROADCAST_URL,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
    )
    http_json(req, retries=2)


def main():
    api_key = os.environ["CWA_API_KEY"]
    token = os.environ["LINE_CHANNEL_ACCESS_TOKEN"]

    # 每天都發送（含國定假日、休假日）
    wait_until_send_time()
    message = build_message(fetch_forecast(api_key))
    print(message["altText"])
    broadcast_line(token, message)
    print("已發送給所有 LINE 好友")


if __name__ == "__main__":
    main()
