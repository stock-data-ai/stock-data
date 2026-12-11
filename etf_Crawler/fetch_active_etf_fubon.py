# /// script
# requires-python = ">=3.9"
# dependencies = [
#   "requests",
#   "beautifulsoup4",
# ]
# ///
"""
fetch_active_etf_fubon.py

從富邦投信 websys 系統爬取主動型 ETF 每日持股明細，
更新 src/data/etf/{code}.json 的 topHoldings 與 holdingsHistory 欄位。
另有被動式入口 fetch_passive()（PASSIVE_ETFS，由 run_passive_etf.py 呼叫：股票、子基金、債券、期貨）。

原理：
  https://websys.fsit.com.tw/FubonETF/Fund/Assets.aspx?stkId={code}
  頁面為伺服器渲染 ASP.NET，持股資料直接嵌入 HTML 表格，無需額外 API。
  主站 www.fsit.com.tw 有地理封鎖，websys 子域名可正常存取。

  同一頁還有期貨表（表頭「期貨代碼」，名稱前綴「YYYY/MM」，口數帶正負號）、
  子基金表（「基金代碼」：子 ETF、貨幣基金，單位數四捨五入成整數）、債券表（「債券代碼」：ISIN、面額）、
  現金表（「項目」：保證金、現金、應收付、遠匯）、附買回明細（「代號／名稱／金額」）。
  被動式收股票、子基金、債券、期貨；現金表與附買回不收。

支援 ETF：
  主動式 00405A  富邦台灣龍耀主動式ETF基金
  被動式 見 PASSIVE_ETFS

用法：
    uv run etf_Crawler/fetch_active_etf_fubon.py          # 更新全部
    uv run etf_Crawler/fetch_active_etf_fubon.py 00405A   # 更新指定
"""

import re
import sys
import time
from etf_utils import (classify_holding_code, clean_holding_name, create_session, futures_holding, parse_number,
                       prev_trading_day, write_github_output, write_holdings_update)
from pathlib import Path
from typing import Optional

try:
    import requests
    from bs4 import BeautifulSoup
except ImportError:
    print("缺少依賴，請先執行：uv add requests beautifulsoup4")
    sys.exit(1)

REPO_ROOT = Path(__file__).parent.parent
ETF_DATA_DIR = REPO_ROOT / "src/data/etf"

BASE_URL = "https://websys.fsit.com.tw/FubonETF/Fund/Assets.aspx?stkId={code}"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
}

FUBON_ACTIVE_ETFS = [
    "00405A",  # 富邦台灣龍耀主動式ETF基金
]

session = create_session()


_YM_PREFIX = re.compile(r"^\s*(\d{4})/(\d{1,2})\s*")


def _parse_futures(etf_code: str, soup) -> list:
    """期貨表 → [{name, weight, shares, foreignCode}]；foreignCode＝契約年月＋期貨代碼（202612WTXZ6F）。"""
    out = []
    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        if not rows:
            continue
        headers = [c.get_text(strip=True) for c in rows[0].find_all(["td", "th"])]
        if not headers or headers[0] != "期貨代碼":
            continue
        for row in rows[1:]:
            cells = [c.get_text(" ", strip=True).replace(",", "") for c in row.find_all(["td", "th"])]
            if len(cells) < 5 or cells[0].endswith("合計"):
                continue
            name, ym = cells[1], ""
            m = _YM_PREFIX.match(name)
            if m:
                ym = f"{m.group(1)}{int(m.group(2)):02d}"
                name = name[m.end():]
            h = futures_holding(etf_code, name, parse_number(cells[4]), parse_number(cells[2]), f"{ym}{cells[0]}")
            if h:
                out.append(h)
    return out


def _parse_stocks(soup) -> list:
    """主動式：第一張「股票代碼」表 → [{name, weight, shares, code}]（代號原樣）。"""
    holdings = []
    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        if not rows:
            continue
        headers = [th.get_text().strip() for th in rows[0].find_all(["td", "th"])]
        if "股票代碼" not in headers:
            continue
        for row in rows[1:]:
            cells = [td.get_text().strip().replace(",", "") for td in row.find_all("td")]
            if len(cells) < 5:
                continue
            code, name, shares_raw, _, weight_raw = cells[0], cells[1], cells[2], cells[3], cells[4]
            try:
                weight = round(float(weight_raw), 2)
                shares = int(float(shares_raw))
            except (ValueError, TypeError):
                continue
            if weight <= 0:
                continue
            holdings.append({"name": name, "weight": weight, "shares": shares, "code": code})
        break
    return holdings


def _fetch_page(etf_code: str, parse=_parse_stocks) -> tuple:
    """回傳 (holdings, soup, tran_date_str)；parse(soup) 有回東西才算成功（失敗重試 3 次），否則 ([], None, None)。"""
    url = BASE_URL.format(code=etf_code)
    print(f"  抓取 {url}")

    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            resp = session.get(url, headers=HEADERS, timeout=30)
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "html.parser")
            txt = soup.get_text()

            m = re.search(r"資料日期[：:](\d{4}/\d{2}/\d{2})", txt)
            tran_date = m.group(1).replace("/", "-") if m else None

            holdings = parse(soup)

            if not holdings:
                print(f"  [WARN] 無持股資料（第 {attempt}/{max_attempts} 次）")
                if attempt < max_attempts:
                    time.sleep(attempt * 10)
                    continue
                return [], None, None

            return holdings, soup, tran_date

        except Exception as e:
            print(f"  [ERROR] 抓取失敗: {e}（第 {attempt}/{max_attempts} 次）")
            if attempt < max_attempts:
                time.sleep(attempt * 10)

    return [], None, None


def fetch_holdings(etf_code: str) -> tuple:
    """
    回傳 (holdings, tran_date_str)
    holdings: [{"name": ..., "weight": ..., "code": ..., "shares": ...}, ...]
    tran_date_str: "2026-06-12" 或 None
    """
    holdings, _, tran_date = _fetch_page(etf_code)
    return holdings, tran_date


# ─── 被動式 ────────────────────────────────────────────────────────────────────
# 被動式 ETF（run_passive_etf.py 使用）：代號 → 官網編號（網址直接帶代號）
PASSIVE_ETFS = {
    "0052": "0052",      # 富邦科技
    "0057": "0057",      # 富邦摩台
    "006208": "006208",  # 富邦台50
    "00692": "00692",    # 富邦公司治理
    "00730": "00730",    # 富邦臺灣優質高息
    "00733": "00733",    # 富邦臺灣中小
    "00892": "00892",    # 富邦台灣半導體
    "00900": "00900",    # 富邦特選高股息30
    "009802": "009802",  # 富邦旗艦50
    "009809": "009809",  # 富邦淨零ESG50
    # 海外股票
    "006205": "006205",  # 富邦上証
    "00639": "00639",    # 富邦深100
    "00645": "00645",    # 富邦日本
    "00652": "00652",    # 富邦印度
    "00662": "00662",    # 富邦NASDAQ
    "00700": "00700",    # 富邦恒生國企
    "00709": "00709",    # 富邦歐洲
    "00717": "00717",    # 富邦美國特別股
    "00783": "00783",    # 富邦中証500
    "00885": "00885",    # 富邦越南
    "00895": "00895",    # 富邦未來車
    "00897": "00897",    # 富邦基因免疫生技
    "00903": "00903",    # 富邦元宇宙
    "00908": "00908",    # 富邦入息REITs+
    "00920": "00920",    # 富邦ESG綠色電力
    "009814": "009814",  # 富邦標普500
    # 債券、多重資產（債券＋子基金＋期貨）
    "00696B": "00696B",  # 富邦美債20年
    "00982D": "00982D",  # 主動富邦動態入息
    "00983D": "00983D",  # 主動富邦複合收益
    # 槓桿／反向（期貨＋子基金）
    "00633L": "00633L",  # 富邦上証正2
    "00634R": "00634R",  # 富邦上証反1
    "00640L": "00640L",  # 富邦日本正2
    "00641R": "00641R",  # 富邦日本反1
    "00653L": "00653L",  # 富邦印度正2
    "00654R": "00654R",  # 富邦印度反1
    "00665L": "00665L",  # 富邦恒生國企正2
    "00666R": "00666R",  # 富邦恒生國企反1
    "00670L": "00670L",  # 富邦NASDAQ正2
    "00671R": "00671R",  # 富邦NASDAQ反1
    "00675L": "00675L",  # 富邦臺灣加權正2
    "00676R": "00676R",  # 富邦臺灣加權反1
}

# 持股標海外收盤日的（與 CMoney 時期同一套標法，比台股型晚一個交易日）。
# 官網只有一個「資料日期」（台灣日期），這些往前一個交易日。
PASSIVE_LAGGED = {
    "00652", "00653L", "00654R", "00662", "00670L", "00671R", "00709", "00717", "00895",
    "00897", "00903", "00908", "00920", "009814", "00696B", "00982D", "00983D",
}

# 被動式收的表（表頭第一欄）：股票、子基金（子 ETF、貨幣基金）、債券；另有期貨表（_parse_futures）。
# 「項目／金額」（保證金、現金、應收付、遠匯）與「代號／名稱／金額」（附買回明細）不收。
_PASSIVE_TABLES = ("股票代碼", "基金代碼", "債券代碼")


def _parse_passive(etf_code: str, soup) -> list:
    """股票、子基金、債券、期貨 → holdings（依權重排序）。"""
    holdings = []
    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        if not rows:
            continue
        headers = [c.get_text(strip=True) for c in rows[0].find_all(["td", "th"])]
        kind = headers[0] if headers else ""
        if kind not in _PASSIVE_TABLES:
            continue
        for row in rows[1:]:
            cells = [c.get_text(" ", strip=True) for c in row.find_all(["td", "th"])]
            if len(cells) < 5 or cells[0].endswith("合計"):
                continue
            weight, qty = parse_number(cells[4]), parse_number(cells[2])
            if weight is None or round(weight, 2) <= 0:
                continue
            entry = {"name": clean_holding_name(cells[1]), "weight": round(weight, 2),
                     "shares": int(round(qty)) if qty is not None else None}
            if kind == "債券代碼":                     # 債券：shares＝面額，代碼（ISIN）放 foreignCode
                if cells[0]:
                    entry["foreignCode"] = cells[0]
            else:
                tw_code, foreign_code = classify_holding_code(cells[0], entry["name"])
                if tw_code:
                    entry["code"] = tw_code
                elif foreign_code:
                    entry["foreignCode"] = foreign_code
            holdings.append(entry)
    holdings += _parse_futures(etf_code, soup)
    holdings.sort(key=lambda h: h["weight"], reverse=True)
    return holdings


def fetch_passive(etf_code: str) -> tuple:
    """被動式：回傳 (holdings, 持股日 YYYY-MM-DD)；抓不到回 ([], None)。"""
    holdings, _, tran_date = _fetch_page(PASSIVE_ETFS[etf_code], parse=lambda soup: _parse_passive(etf_code, soup))
    if not holdings:
        return [], None
    if etf_code in PASSIVE_LAGGED and tran_date:
        tran_date = prev_trading_day(tran_date)
    return holdings, tran_date


def main():
    targets = sys.argv[1:] if len(sys.argv) > 1 else list(FUBON_ACTIVE_ETFS)
    unknown = [t for t in targets if t not in FUBON_ACTIVE_ETFS]
    if unknown:
        print(f"[ERROR] 不支援的 ETF：{', '.join(unknown)}")
        print(f"支援清單：{', '.join(FUBON_ACTIVE_ETFS)}")
        sys.exit(1)

    success, failed, unchanged = 0, [], 0
    results: dict = {}

    for i, etf_code in enumerate(targets):
        print(f"\n[{i+1}/{len(targets)}] {etf_code}")
        holdings, tran_date = fetch_holdings(etf_code)
        if holdings:
            result = write_holdings_update(ETF_DATA_DIR / f"{etf_code}.json", etf_code, holdings, tran_date)
            if result is True:
                success += 1
                results[etf_code] = ("updated", tran_date or "")
            elif result == "unchanged":
                unchanged += 1
                results[etf_code] = ("unchanged", tran_date or "")
            else:
                failed.append(etf_code)
                results[etf_code] = ("failed", "")
        else:
            failed.append(etf_code)
            results[etf_code] = ("failed", "")

        if i < len(targets) - 1:
            time.sleep(1)

    write_github_output(results)
    print(f"\n富邦投信主動 ETF 更新完成 — 已更新: {success}，無變化: {unchanged}，失敗: {len(failed)}/{len(targets)}")
    if failed:
        print(f"失敗: {', '.join(failed)}")
        sys.exit(1)


if __name__ == "__main__":
    main()
