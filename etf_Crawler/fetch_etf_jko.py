# /// script
# requires-python = ">=3.9"
# dependencies = [
#   "requests",
# ]
# ///
"""
fetch_etf_jko.py

從街口投信官網 (jkoam.com) 的「基金成分」API 抓被動式期貨 ETF 持股，
由 run_passive_etf.py 呼叫 fetch_passive；本檔不寫任何資料檔。

支援 ETF（PASSIVE_ETFS，代號 → 官網 FundNo）：
  00693U  期街口S&P黃豆      34
  00715L  期街口布蘭特正2    39
  00763U  期街口道瓊銅       51

來源：POST https://www.jkoam.com/webapi/api/Fund/GetFundConstituent  JSON {"FundNo": "34"}
  官網 ETF 頁「基金成分」呼叫的 API，不需登入；只回最新一天（沒有日期參數）。
  Entries.FundConstituentData.Date（"2026/12/10"）是台股營業日（＝GetFundTradeInfo 的 CSettleDate2），
  持股是前一個交易日的海外收盤（同一份 TradeInfo 的 CNavDate＝12/09），所以持股日＝prev_trading_day(Date)，
  與 CMoney 舊資料標法一致（海外收盤日）。
  Tables[]「期貨投資比例」：Columns 給欄名，RowDetails 每列
    [期貨代號 "S_202703", 期貨名稱 "202703 黃豆期貨", 口數 "372.00", 投資比例 "80.14000 %", 契約年月 "202703"]
    → foreignCode 202703S；名稱去掉開頭的契約年月。
  Item2（資產類別合計）、Item3（保證金、利息、存款）不收。

編號怎麼查：官網 ETF 頁網址或前端送出的 FundNo（GetFundTradeInfo 也用同一編號）。

用法：
    uv run etf_Crawler/fetch_etf_jko.py            # 全部（只印結果，不寫檔）
    uv run etf_Crawler/fetch_etf_jko.py 00693U
"""

import re
import sys
import time

from etf_utils import create_session, futures_holding, parse_number, prev_trading_day

try:
    import requests
except ImportError:
    print("缺少依賴，請先執行：uv add requests")
    sys.exit(1)

URL = "https://www.jkoam.com/webapi/api/Fund/GetFundConstituent"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Content-Type": "application/json",
    "Accept": "application/json",
    "Origin": "https://www.jkoam.com",
    "Referer": "https://www.jkoam.com/",
}

# 被動式 ETF（run_passive_etf.py 使用）：代號 → 官網編號
PASSIVE_ETFS = {
    "00693U": "34",  # 期街口S&P黃豆
    "00715L": "39",  # 期街口布蘭特正2
    "00763U": "51",  # 期街口道瓊銅
}
# 全是海外期貨：持股標海外收盤日，比台股型晚一個交易日（run_passive_etf.py 據此把應有日期往前一天）
PASSIVE_LAGGED = set(PASSIVE_ETFS)

REQUEST_GAP_SEC = 1.5
_YM_PREFIX_RE = re.compile(r"^\d{6}\s*")

session: requests.Session = create_session()


def parse_constituent(etf_code: str, data: dict) -> tuple:
    """FundConstituentData → (holdings, 持股日)。"""
    raw_date = str(data.get("Date") or "").strip().replace("/", "-")
    holdings_date = prev_trading_day(raw_date) if len(raw_date) == 10 else None

    holdings: list = []
    for table in data.get("Tables") or []:
        cols = {str(c.get("ColumnsKey") or ""): i for i, c in enumerate(table.get("Columns") or [])}
        if "Future_Code" not in cols:
            continue
        for row in table.get("RowDetails") or []:
            try:
                product = str(row[cols["Future_Code"]]).split("_")[0].strip().upper()
                ym = str(row[cols["Future_Y_M"]]).replace("/", "").strip()
                h = futures_holding(etf_code, _YM_PREFIX_RE.sub("", str(row[cols["Future_Name"]])),
                                    parse_number(row[cols["Future_Percentage"]]),
                                    parse_number(row[cols["Future_Unit"]]), f"{ym}{product}")
            except (KeyError, IndexError):
                continue
            if h:
                holdings.append(h)
    return holdings, holdings_date


def fetch_passive(etf_code: str) -> tuple:
    """被動式：回傳 (holdings, 持股日 YYYY-MM-DD)；抓不到回 ([], None)。"""
    fund_no = PASSIVE_ETFS.get(etf_code)
    if not fund_no:
        print(f"  [ERROR] 不支援的被動式 ETF：{etf_code}")
        return [], None
    try:
        resp = session.post(URL, json={"FundNo": fund_no}, headers=HEADERS, timeout=45)
        resp.raise_for_status()
        body = resp.json()
    except Exception as e:
        print(f"  [ERROR] {etf_code} 抓取失敗：{e}")
        return [], None
    data = (body.get("Entries") or {}).get("FundConstituentData") or {}
    if body.get("StatusCode") != 0 or not data:
        print(f"  [ERROR] {etf_code} 回應異常：StatusCode={body.get('StatusCode')} {body.get('Message')}")
        return [], None
    holdings, holdings_date = parse_constituent(etf_code, data)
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
        print(f"{code} 持股日 {holdings_date}：{len(holdings)} 筆期貨")
        for h in holdings:
            print(f"  {h}")


if __name__ == "__main__":
    main()
