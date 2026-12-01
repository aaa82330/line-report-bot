"""臺鐵資料檢查：印出 TDX 上指定車次的今日時刻、即時誤點、營運通阻，不推 LINE。
手動執行，用來確認資料格式與班次狀態。

需要的環境變數：TDX_CLIENT_ID、TDX_CLIENT_SECRET
選用：TRAINS（逗號分隔車次，預設 4152,4191）
"""

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

TOKEN_URL = "https://tdx.transportdata.tw/auth/realms/TDXConnect/protocol/openid-connect/token"
API = "https://tdx.transportdata.tw/api/basic"


def get_token():
    body = urllib.parse.urlencode({
        "grant_type": "client_credentials",
        "client_id": os.environ["TDX_CLIENT_ID"],
        "client_secret": os.environ["TDX_CLIENT_SECRET"],
    }).encode()
    req = urllib.request.Request(TOKEN_URL, data=body, method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())["access_token"]


def get(token, path, **params):
    time.sleep(2)  # TDX 免費帳號有每秒次數限制，查太快會被擋（429）
    params.setdefault("$format", "JSON")
    url = f"{API}{path}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}",
                                               "Accept-Encoding": "identity"})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == 3:
                return {"錯誤": str(e)}
            wait = int(e.headers.get("Retry-After") or 0) or 15 * (attempt + 1)
            print(f"（被擋 429，TDX 回覆 Retry-After={e.headers.get('Retry-After')}，等 {wait} 秒重試）")
            time.sleep(wait)
        except Exception as e:  # noqa: BLE001
            return {"錯誤": str(e)}


def show(title, data, limit=4000):
    print(f"\n===== {title} =====")
    print(json.dumps(data, ensure_ascii=False, indent=1)[:limit])


def line_quota():
    """印出 LINE 本月訊息額度與已用則數（只查詢，不推送）。"""
    line_token = os.getenv("LINE_CHANNEL_ACCESS_TOKEN")
    if not line_token:
        return
    print("\n===== LINE 本月額度 =====")
    for label, path in [("額度", "quota"), ("本月已用", "quota/consumption")]:
        req = urllib.request.Request(f"https://api.line.me/v2/bot/message/{path}",
                                     headers={"Authorization": f"Bearer {line_token}"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                print(f"{label}：{resp.read().decode()}")
        except Exception as e:  # noqa: BLE001
            print(f"{label}：查詢失敗 {e}")


def main():
    line_quota()
    if os.getenv("ONLY_QUOTA") == "1":
        return
    token = get_token()
    print("TDX 登入成功")
    trains = [t for t in os.getenv("TRAINS", "4152,4191").replace(" ", "").split(",") if t and t != "none"]

    for no in trains:
        no = no.strip()
        data = get(token, f"/v3/Rail/TRA/DailyTrainTimetable/Today/TrainNo/{no}")
        print(f"\n===== {no} 今日時刻表 =====")
        for t in data.get("TrainTimetables", []):
            info = t["TrainInfo"]
            print(f"車種={info['TrainTypeName']['Zh_tw']} "
                  f"{info['StartingStationName']['Zh_tw']}→{info['EndingStationName']['Zh_tw']} "
                  f"停駛={info.get('SuspendedFlag')} 備註={info.get('Note')}")
            for s in t["StopTimes"]:
                print(f"  {s['StopSequence']:>2} {s['StationID']} {s['StationName']['Zh_tw']}"
                      f" 到{s['ArrivalTime']} 開{s['DepartureTime']} 停駛={s.get('SuspendedFlag')}")
        if "錯誤" in data or not data.get("TrainTimetables"):
            show(f"{no} 今日時刻表（原始）", data, 1500)
        show(f"{no} 列車即時位置(v3)", get(token, f"/v3/Rail/TRA/TrainLiveBoard/TrainNo/{no}"), 1500)
        show(f"{no} 誤點(v2)", get(token, "/v2/Rail/TRA/LiveTrainDelay",
                                  **{"$filter": f"TrainNo eq '{no}'"}), 800)

    # 看格式用：全線目前行駛中的前 2 班
    live = get(token, "/v3/Rail/TRA/TrainLiveBoard", **{"$top": "2"})
    show("全線即時位置（前 2 班，看格式用）", live, 2500)
    show("全線誤點 v2（前 2 班）", get(token, "/v2/Rail/TRA/LiveTrainDelay", **{"$top": "2"}), 1000)
    show("營運通阻(v3 Alert)", get(token, "/v3/Rail/TRA/Alert"), 3000)


if __name__ == "__main__":
    main()
