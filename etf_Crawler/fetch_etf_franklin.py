#!/usr/bin/env python3
"""
富蘭克林華美投信 ETF 持股爬蟲（被動式）

支援 ETF（PASSIVE_ETFS，代號 → 官網 ftftId）：
  00905   富蘭克林華美臺灣Smart        131
  00961   富蘭克林華美台灣高股息成長   162
  00899   FT潔淨能源（海外）            130
  009831  FT核心AI電力算力（海外）      191

資料來源：https://www.ftft.com.tw/official/api（官網前端呼叫的 JSON API，不需登入／token）
  1. GET /etf/share-dates/{ftftId}           可查持股的日期清單（UTC，例："2026-12-09T16:00:00Z"）
  2. GET /etf/shares/{ftftId}?date=YYYYMMDD   該日持股：Secs[] 股票、Futs[] 期貨
  取 share-dates 最新一天。日期一律是 UTC 午夜前 8 小時，換成台北才是持股日
  （2026-12-09T16:00Z＝台北 12/10）。
  海外型也直接用這個台北日期，不往前推：2026-12-11 實測 00899 查 12/03 的權重與 CMoney 標 12-03 的
  31 檔逐筆相同（查 12/04 則全不同），兩邊同一套標法。

  Secs：SecuritiesCode、SecuritiesName、Shares、WeightingPercentage（"31.44%" 字串）
  Futs：FutCode（TX）、FutName（台指期）、Lot（口數）、ContractDate（"2026/12"）、WeightingPercentage
  海外股代號照官網格式（"TSLA US"、"9503 JP"），經 classify_holding_code 放 foreignCode。
  現金、保證金只在 Categories（資產類別合計），不在 Secs／Futs，不會混進持股。

編號怎麼查：POST /official/api/newetf/Fund/List（body {}）回全部 ETF，
  每筆 code（證券代號）對 ftftId。

用法：
  uv run python etf_Crawler/fetch_etf_franklin.py           # 全部，只印結果不寫檔
  uv run python etf_Crawler/fetch_etf_franklin.py 00905     # 指定
"""

import sys
import time
from datetime import datetime

from etf_utils import classify_holding_code, clean_holding_name, create_session, futures_holding, is_non_stock, parse_number
from finance_tools.core.timezone import TAIPEI  # etf_utils 已把 repo root 放進 sys.path

# 被動式 ETF（run_passive_etf.py 使用）：代號 → 官網編號
PASSIVE_ETFS = {"00905": "131", "00961": "162", "00899": "130", "009831": "191"}
# 海外型：要等海外收盤才有持股，可能比台股型晚一個交易日才出（run_passive_etf.py 據此把應有日期往前一天）
PASSIVE_LAGGED = {"00899", "009831"}

API = "https://www.ftft.com.tw/official/api"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
    "Referer": "https://www.ftft.com.tw/",
}
REQUEST_GAP = 1.5  # 同一官網兩次請求至少間隔（秒）

session = create_session()
_last_request = 0.0


def _get_json(path: str, **params):
    global _last_request
    wait = REQUEST_GAP - (time.monotonic() - _last_request)
    if wait > 0:
        time.sleep(wait)
    try:
        resp = session.get(f"{API}{path}", params=params or None, headers=HEADERS, timeout=45)
    finally:
        _last_request = time.monotonic()
    resp.raise_for_status()
    return resp.json()


def _taipei_date(utc_iso: str) -> str:
    """'2026-12-09T16:00:00Z' → '2026-12-10'（台北日期）。"""
    return datetime.fromisoformat(utc_iso.replace("Z", "+00:00")).astimezone(TAIPEI).date().isoformat()


def _parse(etf_code: str, data: dict) -> list:
    holdings = []
    for sec in data.get("Secs") or []:
        try:
            weight = round(parse_number(sec.get("WeightingPercentage")), 2)
            shares = int(float(sec.get("Shares") or 0))
        except (TypeError, ValueError):
            continue
        if weight == 0:
            continue
        name = clean_holding_name(sec.get("SecuritiesName"))
        entry = {"name": name, "weight": weight, "shares": shares}
        tw_code, foreign_code = classify_holding_code(sec.get("SecuritiesCode"), name)
        if tw_code:
            entry["code"] = tw_code
        elif foreign_code:
            entry["foreignCode"] = foreign_code
        holdings.append(entry)

    for fut in data.get("Futs") or []:
        try:
            lots = float(fut.get("Lot") or 0)
        except (TypeError, ValueError):
            continue
        ym = str(fut.get("ContractDate") or "").replace("/", "")
        h = futures_holding(etf_code, fut.get("FutName"), parse_number(fut.get("WeightingPercentage")), lots,
                            f"{ym}{str(fut.get('FutCode') or '').strip().upper()}")
        if h:
            holdings.append(h)
    return holdings


def fetch_passive(etf_code: str) -> tuple:
    """被動式：回傳 (holdings, 持股日 YYYY-MM-DD)；抓不到回 ([], None)。"""
    ftft_id = PASSIVE_ETFS.get(etf_code)
    if not ftft_id:
        return [], None
    try:
        dates = _get_json(f"/etf/share-dates/{ftft_id}")
        if not dates:
            print(f"  {etf_code} 富蘭克林 share-dates 是空的")
            return [], None
        latest = _taipei_date(max(dates))
        data = _get_json(f"/etf/shares/{ftft_id}", date=latest.replace("-", ""))
        asset_date = data.get("AssetDate")
        holdings_date = _taipei_date(asset_date) if asset_date else latest
        if holdings_date != latest:
            print(f"  {etf_code} 富蘭克林 查 {latest} 回 {holdings_date}，以回應的 AssetDate 為準")
        holdings = _parse(etf_code, data)
        if not holdings:
            return [], None
        return holdings, holdings_date
    except Exception as e:  # noqa: BLE001
        print(f"  {etf_code} 富蘭克林抓取失敗：{e}")
        return [], None


if __name__ == "__main__":
    for code in sys.argv[1:] or list(PASSIVE_ETFS):
        h, d = fetch_passive(code)
        futs = [x for x in h if is_non_stock(x)]
        print(f"{code} 持股日 {d}：{len(h) - len(futs)} 檔股票、{len(futs)} 筆期貨")
        for x in h[:5] + futs:
            print("   ", x)
