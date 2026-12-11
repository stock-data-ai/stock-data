# /// script
# requires-python = ">=3.9"
# dependencies = [
#   "requests",
# ]
# ///
"""
fetch_etf_hnfunds.py

從華南永昌投信官網 (hnfunds.com.tw) 的申購買回清單 API 抓被動式 ETF 持股（股票＋期貨），
由 run_passive_etf.py 呼叫 fetch_passive；本檔不寫任何資料檔。

支援 ETF：
  009808  華南永昌台灣優選50
  009818  華南永昌NASDAQ100科技（海外股；BalDate 與 CMoney 同標台股日期，不列 PASSIVE_LAGGED）

來源（官網前端用的公開 API，不需帳號）：
  1. 匿名 token：POST /WEB_API/HN_OW_PROD/Auth/SysLogin，header Client_Id: WFPAPIPublicClient
     → {"access_token": ...}（模組內快取，同一次執行只登入一次）
  2. 持股：POST /WEB_API/HN_OW_PROD/ETF/BuyBack，body {"ETFID": <代號>, "DataDate": null}（null＝最新）
     Data.DataDate 是申購買回清單日；持股日用 Data.Pcf.BalDate（期貨列的 DataDate 同一天），
     都沒有時才用 etf_utils.pcf_to_holdings_date 往回推。
     StockList：StockNo（台股 "2330"、美股 "AAPL US"）／StockName／Share／Weight（Weight 是小數，×100 才是 %）
     Futures：TxID／FutureYM／TxName／Lot／Weight → foreignCode 202612TX
     OtherAsset（現金、保證金、應付贖回款）不收。

用法：
    uv run etf_Crawler/fetch_etf_hnfunds.py            # 全部（只印結果，不寫檔）
    uv run etf_Crawler/fetch_etf_hnfunds.py 009808
"""

import sys
import time
from typing import Optional

from etf_utils import classify_holding_code, clean_holding_name, create_session, futures_holding, pcf_to_holdings_date

try:
    import requests
except ImportError:
    print("缺少依賴，請先執行：uv add requests")
    sys.exit(1)

API_BASE = "https://www.hnfunds.com.tw/WEB_API/HN_OW_PROD"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Content-Type": "application/json",
    "Accept-Language": "zh-TW",
    "Client_Id": "WFPAPIPublicClient",
    "Origin": "https://www.hnfunds.com.tw",
    "Referer": "https://www.hnfunds.com.tw/etf/trading-info/redemption-list",
}

# 被動式 ETF（run_passive_etf.py 使用）：代號 → 官網編號（API 的 ETFID 就是代號）
PASSIVE_ETFS = {
    "009808": "009808",  # 華南永昌台灣優選50
    "009818": "009818",  # 華南永昌NASDAQ100科技
}

REQUEST_GAP_SEC = 1.5

session: requests.Session = create_session()
_token: Optional[str] = None


def _auth_headers() -> dict:
    """匿名 token 快取在模組內；第一次呼叫時登入。"""
    global _token
    if _token is None:
        resp = session.post(f"{API_BASE}/Auth/SysLogin", headers=HEADERS, timeout=30)
        resp.raise_for_status()
        _token = resp.json().get("access_token") or ""
        if not _token:
            raise RuntimeError("SysLogin 沒有回傳 access_token")
        time.sleep(REQUEST_GAP_SEC)
    return {**HEADERS, "Authorization": f"Bearer {_token}"}


def _iso(value) -> Optional[str]:
    """'2026-12-10T00:00:00+08:00' → '2026-12-10'。"""
    s = str(value or "")[:10]
    return s if len(s) == 10 and s[4] == "-" else None


def parse_buyback(etf_code: str, data: dict) -> tuple:
    """BuyBack 的 Data → (holdings, 持股日)。"""
    futures = data.get("Futures") or []
    holdings_date = (_iso((data.get("Pcf") or {}).get("BalDate"))
                     or next((_iso(f.get("DataDate")) for f in futures if _iso(f.get("DataDate"))), None)
                     or pcf_to_holdings_date(_iso(data.get("DataDate"))))

    holdings: list = []
    for s in data.get("StockList") or []:
        weight, shares = s.get("Weight"), s.get("Share")
        if weight is None or round(weight * 100, 2) <= 0:
            continue
        entry: dict = {"name": clean_holding_name(s.get("StockName")), "weight": round(weight * 100, 2),
                       "shares": int(shares) if shares is not None else None}
        tw_code, foreign_code = classify_holding_code(s.get("StockNo"), entry["name"])
        if tw_code:
            entry["code"] = tw_code
        elif foreign_code:
            entry["foreignCode"] = foreign_code
        holdings.append(entry)

    for f in futures:
        product = str(f.get("TxID") or "").strip().upper()
        ym = str(f.get("FutureYM") or "").strip()
        weight = f.get("Weight")
        h = futures_holding(etf_code, f.get("TxName"), weight * 100 if weight is not None else None,
                            f.get("Lot"), f"{ym}{product}")
        if h:
            holdings.append(h)
    return holdings, holdings_date


def fetch_passive(etf_code: str) -> tuple:
    """被動式：回傳 (holdings, 持股日 YYYY-MM-DD)；抓不到回 ([], None)。"""
    etf_id = PASSIVE_ETFS.get(etf_code)
    if not etf_id:
        print(f"  [ERROR] 不支援的被動式 ETF：{etf_code}")
        return [], None
    try:
        resp = session.post(f"{API_BASE}/ETF/BuyBack", headers=_auth_headers(),
                            json={"ETFID": etf_id, "DataDate": None}, timeout=30)
        resp.raise_for_status()
        body = resp.json()
    except Exception as e:
        print(f"  [ERROR] {etf_code} 抓取失敗：{e}")
        return [], None
    data = body.get("Data") or {}
    if body.get("ResultCode") != "00" or data.get("ETFID") != etf_id:
        print(f"  [ERROR] {etf_code} 回應異常：ResultCode={body.get('ResultCode')} {body.get('Message')}")
        return [], None
    holdings, holdings_date = parse_buyback(etf_code, data)
    if not holdings or not holdings_date:
        print(f"  [ERROR] {etf_code} 解析不到持股或持股日")
        return [], None
    return holdings, holdings_date


def main():
    targets = sys.argv[1:] or list(PASSIVE_ETFS)
    for i, code in enumerate(targets):
        if i:
            time.sleep(REQUEST_GAP_SEC)
        holdings, holdings_date = fetch_passive(code)
        futures = [h for h in holdings if not h.get("code")]
        print(f"{code} 持股日 {holdings_date}：{len(holdings) - len(futures)} 檔股票、{len(futures)} 筆其他")
        for h in holdings:
            print(f"  {h}")


if __name__ == "__main__":
    main()
