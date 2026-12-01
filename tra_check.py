"""臺鐵資料檢查：印出 TDX 上指定車次的今日時刻、即時誤點、營運通阻，不推 LINE。
手動執行，用來確認資料格式與班次狀態。

需要的環境變數：TDX_CLIENT_ID、TDX_CLIENT_SECRET
選用：TRAINS（逗號分隔車次，預設 4152,4191）
"""

import json
import os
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
    params.setdefault("$format", "JSON")
    url = f"{API}{path}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}",
                                               "Accept-Encoding": "identity"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())
    except Exception as e:  # noqa: BLE001
        return {"錯誤": str(e)}


def show(title, data, limit=4000):
    print(f"\n===== {title} =====")
    print(json.dumps(data, ensure_ascii=False, indent=1)[:limit])


def main():
    token = get_token()
    print("TDX 登入成功")
    trains = os.getenv("TRAINS", "4152,4191").split(",")

    for name in ["鶯歌", "臺北"]:
        show(f"車站 {name}", get(token, "/v3/Rail/TRA/Station",
                               **{"$filter": f"StationName/Zh_tw eq '{name}'",
                                  "$select": "StationID,StationName"}), 800)

    for no in trains:
        no = no.strip()
        show(f"{no} 今日時刻表", get(token, f"/v3/Rail/TRA/DailyTrainTimetable/Today/TrainNo/{no}"))
        show(f"{no} 列車即時位置(v3)", get(token, f"/v3/Rail/TRA/TrainLiveBoard/TrainNo/{no}"), 2000)
        show(f"{no} 誤點(v2)", get(token, "/v2/Rail/TRA/LiveTrainDelay",
                                  **{"$filter": f"TrainNo eq '{no}'"}), 1000)

    show("營運通阻(v3 Alert)", get(token, "/v3/Rail/TRA/Alert"), 3000)


if __name__ == "__main__":
    main()
