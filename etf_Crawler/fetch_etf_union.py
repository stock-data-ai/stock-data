# /// script
# requires-python = ">=3.9"
# dependencies = [
#   "requests",
#   "beautifulsoup4",
# ]
# ///
"""
fetch_etf_union.py

從聯邦投信官網 (usitc.com.tw) 的「申購買回清單」頁抓被動式 ETF 持股（股票＋期貨），
由 run_passive_etf.py 呼叫 fetch_passive；本檔不寫任何資料檔。

支援 ETF：
  009804  聯邦台灣精彩50

來源：POST https://www.usitc.com.tw/CustCenter/BuyBackList（表單 FundNo=<代號>&sDate=YYYY-MM-DD）。
      2026-12-11 實測：sDate 空字串回「查無任何資料」；sDate 對的是持股日（sDate=12-01 → 資料日期 12-01、
      申購買回清單 12-02），給今天會回最近一份。所以從台北今天往回逐日查，第一份有持股的就是最新。
      回應是 HTML，「基金成分股」分頁有：
        資料日期（持股日；頁面上的申購買回清單日是下一個交易日，不用）
        期貨表：期貨代碼／期貨名稱／口數／權重(%)／契約年月 → foreignCode 202612TX
        股票表：股票代號／股票名稱／股數／權重(%)；名稱尾端的「*」去掉（國巨*）

用法：
    uv run etf_Crawler/fetch_etf_union.py            # 全部（只印結果，不寫檔）
    uv run etf_Crawler/fetch_etf_union.py 009804
"""

import re
import sys
import time

from etf_utils import classify_holding_code, clean_holding_name, create_session, futures_holding, parse_number, prev_trading_day
from finance_tools.core.timezone import taipei_today  # noqa: E402

try:
    import requests
    from bs4 import BeautifulSoup
except ImportError:
    print("缺少依賴，請先執行：uv add requests beautifulsoup4")
    sys.exit(1)

URL = "https://www.usitc.com.tw/CustCenter/BuyBackList"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-TW,zh;q=0.9",
    "Referer": URL,
}

# 被動式 ETF（run_passive_etf.py 使用）：代號 → 官網編號（表單 FundNo 就是代號）
PASSIVE_ETFS = {
    "009804": "009804",  # 聯邦台灣精彩50
}

REQUEST_GAP_SEC = 1.5
LOOKBACK_TRADING_DAYS = 5
_DATE_RE = re.compile(r"資料日期[:：]\s*(\d{4})[-/](\d{1,2})[-/](\d{1,2})")

session: requests.Session = create_session()


def _table_rows(soup: BeautifulSoup, first_header: str) -> list:
    """找第一欄表頭是 first_header 的表格，回傳每列 {欄名: 值}。"""
    for table in soup.find_all("table"):
        headers = [" ".join(th.get_text().split()) for th in table.find_all("th")]
        if headers and headers[0] == first_header:
            rows = []
            for tr in table.find_all("tr"):
                cells = [" ".join(td.get_text().split()) for td in tr.find_all("td")]
                if len(cells) == len(headers):
                    rows.append(dict(zip(headers, cells)))
            return rows
    return []


def parse_page(etf_code: str, page_html: str) -> tuple:
    """申購買回清單頁 → (holdings, 持股日)。"""
    soup = BeautifulSoup(page_html, "html.parser")
    pane = soup.find(id="list-pbl") or soup          # 「基金成分股」分頁
    m = _DATE_RE.search(" ".join(pane.get_text().split()))
    holdings_date = f"{m[1]}-{int(m[2]):02d}-{int(m[3]):02d}" if m else None

    holdings: list = []
    for rec in _table_rows(pane, "股票代號"):
        weight, shares = parse_number(rec.get("權重(%)")), parse_number(rec.get("股數"))
        if weight is None or round(weight, 2) <= 0:
            continue
        entry: dict = {"name": clean_holding_name(rec.get("股票名稱")), "weight": round(weight, 2),
                       "shares": int(shares) if shares is not None else None}
        tw_code, foreign_code = classify_holding_code(rec.get("股票代號"), entry["name"])
        if tw_code:
            entry["code"] = tw_code
        elif foreign_code:
            entry["foreignCode"] = foreign_code
        holdings.append(entry)

    for rec in _table_rows(pane, "期貨代碼"):
        product = str(rec.get("期貨代碼", "")).strip().upper()
        ym = str(rec.get("契約年月", "")).replace("/", "").strip()
        h = futures_holding(etf_code, rec.get("期貨名稱"), parse_number(rec.get("權重(%)")),
                            parse_number(rec.get("口數")), f"{ym}{product}")
        if h:
            holdings.append(h)
    return holdings, holdings_date


def fetch_passive(etf_code: str) -> tuple:
    """被動式：回傳 (holdings, 持股日 YYYY-MM-DD)；抓不到回 ([], None)。"""
    fund_no = PASSIVE_ETFS.get(etf_code)
    if not fund_no:
        print(f"  [ERROR] 不支援的被動式 ETF：{etf_code}")
        return [], None
    d = taipei_today().isoformat()
    for i in range(LOOKBACK_TRADING_DAYS + 1):
        if i:
            time.sleep(REQUEST_GAP_SEC)
        try:
            resp = session.post(URL, data={"FundNo": fund_no, "sDate": d}, headers=HEADERS, timeout=45)
            resp.raise_for_status()
        except Exception as e:
            print(f"  [ERROR] {etf_code} 抓取失敗：{e}")
            return [], None
        # 標題「聯邦台灣精彩50ETF基金 ( 009804 )」；下拉選單一定有代號，不能拿來判斷
        if re.search(rf"\(\s*{fund_no}\s*\)", resp.text):
            holdings, holdings_date = parse_page(etf_code, resp.text)
            if holdings and holdings_date:
                return holdings, holdings_date
        d = prev_trading_day(d)
    print(f"  [ERROR] {etf_code} 近 {LOOKBACK_TRADING_DAYS} 個交易日都解析不到持股或資料日期")
    return [], None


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
