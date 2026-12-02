"""台股上市／上櫃／興櫃公司基本資料（公開資訊觀測站開放資料 t187ap03）——兩個 repo 唯一的抓取入口。

    上市  mopsfin.twse.com.tw/opendata/t187ap03_L.csv
    上櫃  mopsfin.twse.com.tw/opendata/t187ap03_O.csv
    興櫃  mopsfin.twse.com.tw/opendata/t187ap03_R.csv

三份欄位相同（中文欄名，含英文簡稱、產業別、已發行股數），政府資料開放授權。
證交所／櫃買 openapi 上的 t187ap03_L、mopsfin_t187ap03_O／R 是同一份資料的 JSON 版
（2026-12-02 逐欄比對代號、簡稱、英文簡稱、產業別、股數全同）；兩個 repo 一律只用這三份 CSV。

使用者：
- 品質檢查 `orchestration/check_quality`：官方現存名單（抓下市殘留）。
- 處置股預測 `disposition/p1_reconcile`：上市發行股數、產業別。
- 名冊快照 `tasks.run_update_company_roster` → `src/data/market/tw-company-roster/{listed,otc,emerging}.csv`
  （**原樣保存**），stock_map 的名冊更新（scripts/data/update_companies.py，pandas 讀 CSV 的型別推斷是
  companies-all.json 已發布的型別）與英文名對照表（scripts/i18n/fetch-tw-company-names.mjs）讀這份。
"""
import csv
import io
import time

from finance_tools.utils.http_fetch import get_bytes

# (板別, 網址)。板別名與 stock_map companies-all 的 `board` 同；**順序是優先序**（轉板當週兩板都列著，取前面那板）。
SOURCES = [
    ("listed", "https://mopsfin.twse.com.tw/opendata/t187ap03_L.csv"),
    ("otc", "https://mopsfin.twse.com.tw/opendata/t187ap03_O.csv"),
    ("emerging", "https://mopsfin.twse.com.tw/opendata/t187ap03_R.csv"),
]
# 合理下界（2026-12 實測：上市 1098、上櫃 900、興櫃 379）。低於此值視為殘缺回應，不採用。
MIN_ROWS = {"listed": 900, "otc": 700, "emerging": 200}
HEADERS = {"User-Agent": "Mozilla/5.0"}


def parse(raw: bytes) -> list[dict]:
    """CSV bytes → 每列 {欄名: 字串}。公司代號去空白。欄位不對就報錯（版面改了要讓人看到）。"""
    rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))))
    if not rows or "公司代號" not in rows[0] or "公司簡稱" not in rows[0]:
        raise ValueError("公司基本資料 CSV 欄位不符")
    for r in rows:
        r["公司代號"] = (r["公司代號"] or "").strip()
    return rows


def fetch_raw(board: str) -> bytes:
    """一個板別的原始 CSV；暫時性錯誤重試三次，筆數低於下界報錯。"""
    url = dict(SOURCES)[board]
    for attempt in range(3):
        try:
            raw = get_bytes(url, headers=HEADERS, timeout=60)
            n = len(parse(raw))
            if n < MIN_ROWS[board]:
                raise ValueError(f"{board} 只有 {n} 筆（下界 {MIN_ROWS[board]}），疑似殘缺")
            return raw
        except Exception:
            if attempt == 2:
                raise
            time.sleep(2 + attempt * 3)


def fetch_rows(board: str) -> list[dict]:
    return parse(fetch_raw(board))
