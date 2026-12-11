#!/usr/bin/env python3
"""
玉山投信 ETF 持股爬蟲（被動式）

支援 ETF（PASSIVE_ETFS，代號 → 官網 FundID）：
  009803  玉山台灣領袖50             50
  009810  玉山全球藍籌100（海外）     51
  009827  玉山未來全球算力（海外）    53

資料來源：POST https://www.esunam.com/ETFAPI/GetFundAssets  JSON {"FundID": "50"}
  官網 ETF 頁「基金資產」區塊呼叫的 API，不需登入；只回最新一天（沒有日期參數）。
  Entries.Data.FundAsset.NavDate（"2026/12/10"）＝持股日。海外型的 NavDate 本身就是海外收盤日
  （2026-12-11 上午台股型 12/10、海外型 12/09），與 CMoney 同一套標法，不另換算。
  Entries.Data.Table[]：依 TableTitle 分表
    「股票」[股票代號, 股票名稱, 股數, 權重(%)]；海外股代號照官網格式（"AAPL US"、"6861 JP"）
    「期貨」[期貨代號, 期貨名稱, 口數, 權重(%), 契約年月("2026/12")]
    TableTitle 為空的那張是資產類別合計（股票／期貨／現金／保證金），不收。

網站有 Incapsula 防護：每檔只打一次、兩次請求間隔 2 秒以上；回應不是 JSON（被擋）就直接放棄，
不重試、不繞過。

編號怎麼查：官網 ETF 商品頁網址或前端送出的 FundID（同一編號也用於 GetFundTradeInfo 的 FundNo）。

用法：
  uv run python etf_Crawler/fetch_etf_esun.py            # 全部，只印結果不寫檔
  uv run python etf_Crawler/fetch_etf_esun.py 009803     # 指定
"""

import sys
import time

from etf_utils import classify_holding_code, clean_holding_name, create_session, futures_holding, is_non_stock, parse_number

# 被動式 ETF（run_passive_etf.py 使用）：代號 → 官網編號
PASSIVE_ETFS = {"009803": "50", "009810": "51", "009827": "53"}
# 海外型：持股標海外收盤日，可能比台股型晚一個交易日才出（run_passive_etf.py 據此把應有日期往前一天）
PASSIVE_LAGGED = {"009810", "009827"}

ASSETS_URL = "https://www.esunam.com/ETFAPI/GetFundAssets"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Content-Type": "application/json",
    "Accept": "application/json",
    "Origin": "https://www.esunam.com",
    "Referer": "https://www.esunam.com/",
}
REQUEST_GAP = 2.0  # Incapsula：兩次請求至少間隔（秒）

session = create_session()
_last_request = 0.0


def _post(fund_id: str) -> dict:
    global _last_request
    wait = REQUEST_GAP - (time.monotonic() - _last_request)
    if wait > 0:
        time.sleep(wait)
    try:
        resp = session.post(ASSETS_URL, json={"FundID": fund_id}, headers=HEADERS, timeout=45)
    finally:
        _last_request = time.monotonic()
    resp.raise_for_status()
    try:
        return resp.json()
    except ValueError:
        blocked = "incapsula" in resp.text.lower() or "_incapsula_resource" in resp.text.lower()
        raise RuntimeError("被 Incapsula 擋下（回應不是 JSON）" if blocked
                           else f"回應不是 JSON：{resp.text[:120]!r}") from None


def _parse(etf_code: str, data: dict) -> tuple:
    body = ((data.get("Entries") or {}).get("Data")) or {}
    nav_date = str((body.get("FundAsset") or {}).get("NavDate") or "").strip()
    holdings_date = nav_date.replace("/", "-") if len(nav_date) == 10 else None

    holdings = []
    for table in body.get("Table") or []:
        title = str(table.get("TableTitle") or "").strip()
        cols = {str(c.get("Name") or "").strip(): i for i, c in enumerate(table.get("Columns") or [])}
        for row in table.get("Rows") or []:
            try:
                if title == "股票":
                    weight = round(parse_number(row[cols["權重(%)"]]), 2)
                    shares = int(parse_number(row[cols["股數"]]))
                    if weight == 0:
                        continue
                    name = clean_holding_name(row[cols["股票名稱"]])
                    entry = {"name": name, "weight": weight, "shares": shares}
                    tw_code, foreign_code = classify_holding_code(row[cols["股票代號"]], name)
                    if tw_code:
                        entry["code"] = tw_code
                    elif foreign_code:
                        entry["foreignCode"] = foreign_code
                    holdings.append(entry)
                elif title == "期貨":
                    ym = str(row[cols["契約年月"]]).replace("/", "").strip()
                    h = futures_holding(etf_code, row[cols["期貨名稱"]], parse_number(row[cols["權重(%)"]]),
                                        parse_number(row[cols["口數"]]), f"{ym}{str(row[cols['期貨代號']]).strip().upper()}")
                    if h:
                        holdings.append(h)
            except (KeyError, IndexError, TypeError, ValueError):
                continue
    return holdings, holdings_date


def fetch_passive(etf_code: str) -> tuple:
    """被動式：回傳 (holdings, 持股日 YYYY-MM-DD)；抓不到回 ([], None)。"""
    fund_id = PASSIVE_ETFS.get(etf_code)
    if not fund_id:
        return [], None
    try:
        holdings, holdings_date = _parse(etf_code, _post(fund_id))
    except Exception as e:  # noqa: BLE001
        print(f"  {etf_code} 玉山抓取失敗：{e}")
        return [], None
    if not holdings or not holdings_date:
        print(f"  {etf_code} 玉山回應沒有持股或持股日")
        return [], None
    return holdings, holdings_date


if __name__ == "__main__":
    for code in sys.argv[1:] or list(PASSIVE_ETFS):
        h, d = fetch_passive(code)
        futs = [x for x in h if is_non_stock(x)]
        print(f"{code} 持股日 {d}：{len(h) - len(futs)} 檔股票、{len(futs)} 筆期貨")
        for x in h[:5] + futs:
            print("   ", x)
