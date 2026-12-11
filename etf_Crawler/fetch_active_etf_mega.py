# /// script
# requires-python = ">=3.9"
# dependencies = [
#   "requests",
#   "beautifulsoup4",
# ]
# ///
"""
fetch_active_etf_mega.py

從兆豐投信官網 (megafunds.com.tw) 爬取主動型 ETF 每日持股明細，
更新 src/data/etf/{code}.json 的 topHoldings 與 holdingsHistory 欄位。

支援 ETF：
  主動式 00996A  主動兆豐台灣豐收 (ID: 23)
  被動式 見 PASSIVE_ETFS；入口 fetch_passive()（run_passive_etf.py 呼叫，股票＋期貨）

兆豐官網擋 GitHub Actions（403），本機抓得到。
"""

import json
import re
import sys
import time
from datetime import date, datetime
from etf_utils import create_session, write_github_output, write_holdings_update, classify_holding_code
from etf_utils import clean_holding_name, futures_holding, parse_number
from pathlib import Path
from typing import Optional, List, Dict, Any

try:
    import requests
    from bs4 import BeautifulSoup
except ImportError:
    print("缺少依賴，請先執行：uv add requests beautifulsoup4")
    sys.exit(1)

REPO_ROOT = Path(__file__).parent.parent
ETF_DATA_DIR = REPO_ROOT / "src/data/etf"

BASE_URL = "https://www.megafunds.com.tw/MEGA/etf/etf_product.aspx?id={fund_id}"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
}

# 兆豐投信主動型 ETF 代號與內部 ID 映射
MEGA_ACTIVE_ETFS = {
    "00996A": "23",  # 主動兆豐台灣豐收
}

session = create_session()

_DATE_RE = re.compile(r"(\d{4})/(\d{2})/(\d{2})")


def _parse_date(soup) -> Optional[str]:
    """持股日：「持股比重 資料來源：兆豐投信，2026/12/10」；找不到才取頁面第一個日期。"""
    for tag in (soup.find(string=re.compile("資料來源")), soup.find(string=_DATE_RE)):
        match = _DATE_RE.search(tag) if tag else None
        if match:
            return f"{match.group(1)}-{match.group(2)}-{match.group(3)}"
    return None


def _parse_stock_rows(rows) -> list:
    """#fund_content_list_1 的 div.fund-info 列（代號、名稱、股數、權重）→ holdings。"""
    holdings = []
    for row in rows:
        cols = row.find_all("div", class_="fund-content")
        if len(cols) < 4:
            continue

        code_raw = cols[0].get_text(strip=True)
        name = cols[1].get_text(strip=True)
        shares_raw = cols[2].get_text(strip=True).replace(",", "")
        weight_raw = cols[3].get_text(strip=True).replace("%", "").strip()

        try:
            weight = round(float(weight_raw), 2)
            shares = int(float(shares_raw))
        except (ValueError, TypeError):
            continue

        if weight <= 0:
            continue

        entry = {
            "name": name,
            "weight": weight,
            "shares": shares if shares > 0 else None,
        }

        tw_code, foreign_code = classify_holding_code(code_raw, entry["name"])
        if tw_code:
            entry["code"] = tw_code
        elif foreign_code:
            entry["foreignCode"] = foreign_code

        holdings.append(entry)
    return holdings


def fetch_holdings(etf_code: str) -> tuple:
    """
    回傳 (holdings, tran_date_str)
    holdings: [{"name": ..., "weight": ..., "code": ..., "shares": ...}, ...]
    tran_date_str: "2026-04-30" 或 None
    """
    fund_id = MEGA_ACTIVE_ETFS.get(etf_code)
    if not fund_id:
        print(f"  [ERROR] 未知的 ETF 代號: {etf_code}")
        return [], None

    url = BASE_URL.format(fund_id=fund_id)
    print(f"  抓取 {etf_code} (URL: {url})...")

    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            resp = session.get(url, headers=HEADERS, timeout=45)
            resp.raise_for_status()

            soup = BeautifulSoup(resp.text, "html.parser")

            tran_date = _parse_date(soup)

            holdings_container = soup.find(id="fund_content_list_1")
            if not holdings_container:
                print(f"  [WARN] 找不到持股容器 (fund_content_list_1)（第 {attempt}/{max_attempts} 次）")
                if attempt < max_attempts:
                    time.sleep(attempt * 10)
                    continue
                return [], None

            rows = holdings_container.find_all("div", class_="fund-info")
            if not rows:
                print(f"  [WARN] 找不到持股項目 (fund-info)（第 {attempt}/{max_attempts} 次）")
                if attempt < max_attempts:
                    time.sleep(attempt * 10)
                    continue
                return [], None

            return _parse_stock_rows(rows), tran_date

        except Exception as e:
            print(f"  [ERROR] 抓取失敗: {e}（第 {attempt}/{max_attempts} 次）")
            if attempt < max_attempts:
                time.sleep(attempt * 10)

    return [], None

# ─── 被動式 ────────────────────────────────────────────────────────────────────
# 被動式 ETF（run_passive_etf.py 使用）：代號 → 官網 id（etf_product.aspx?id=）
PASSIVE_ETFS = {
    "00690": "5",   # 兆豐藍籌30
    "00911": "16",  # 兆豐洲際半導體（持有美股，foreignCode 如 AMD_US）
    "00913": "17",  # 兆豐台灣晶圓製造
    "00921": "18",  # 兆豐龍頭等權重
    "00932": "19",  # 兆豐永續高息等權
    "00943": "20",  # 兆豐電子高息等權
    "00982T": "22",  # 平衡兆豐台美動能（台股＋美國公債）
    "009832": "24",  # 兆豐美國黃金（美股，foreignCode 如 NEM_US）
}
# 持股標海外收盤日的被動式（比台股晚一個交易日）：run_passive_etf.py 據此把應有日期往前一天。
# 頁面只有一個日期「資料來源：兆豐投信，YYYY/MM/DD」、也查不到歷史，無法逐筆對 CMoney 舊資料；
# 2026-12-11 下午抓到 12/10，公債市值與統一 00931B（12-09）、中信 00795B（12-10）都不同，
# 判斷是淨值日（與 CMoney 同一套標法），不換算。
PASSIVE_LAGGED = {"00982T", "009832"}


def fetch_passive(etf_code: str) -> tuple:
    """被動式：回傳 (holdings, 持股日 YYYY-MM-DD)；抓不到回 ([], None)。

    同一頁（一次請求、不重試）：股票同主動式（#fund_content_list_1），期貨在「基金配置 → 期貨」
    分頁的 #fund_content_list_2（期貨代號、名稱、契約年月 YYYY/MM、口數、權重），債券在「債券」分頁的
    #fund_content_list_6（ISIN、名稱、面額、市值、權重）；*_mobile 是手機版重複的一份，不取。
    兆豐官網擋 GitHub Actions（403），只有本機抓得到。
    """
    resp = session.get(BASE_URL.format(fund_id=PASSIVE_ETFS[etf_code]), headers=HEADERS, timeout=45)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    container = soup.find(id="fund_content_list_1")
    if not container:
        print(f"  [WARN] {etf_code} 找不到持股容器 (fund_content_list_1)")
        return [], None
    holdings = _parse_stock_rows(container.find_all("div", class_="fund-info"))

    futures = soup.find(id="fund_content_list_2")
    for row in futures.find_all("div", class_="fund-info") if futures else []:
        cols = [c.get_text(strip=True) for c in row.find_all("div", class_="fund-content")]
        if len(cols) < 5:
            continue
        symbol, name, ym, lots_raw, weight_raw = cols[:5]
        h = futures_holding(etf_code, name, parse_number(weight_raw), parse_number(lots_raw),
                            f"{ym.replace('/', '')}{symbol}")
        if h:
            holdings.append(h)

    bonds = soup.find(id="fund_content_list_6")   # 債券（平衡型）：代號＝ISIN、名稱、面額、市值、權重
    for row in bonds.find_all("div", class_="fund-info") if bonds else []:
        cols = [c.get_text(strip=True) for c in row.find_all("div", class_="fund-content")]
        if len(cols) < 5:
            continue
        weight, face = parse_number(cols[4]), parse_number(cols[2])
        if weight is None or round(weight, 2) <= 0:
            continue
        entry = {"name": clean_holding_name(cols[1]), "weight": round(weight, 2),
                 "shares": int(round(face)) if face is not None else None}
        if cols[0]:
            entry["foreignCode"] = cols[0]
        holdings.append(entry)

    holdings.sort(key=lambda h: h["weight"], reverse=True)
    return holdings, _parse_date(soup)


def update_etf_json(etf_code: str, holdings: list, tran_date: Optional[str]) -> bool:
    return write_holdings_update(
        ETF_DATA_DIR / f"{etf_code}.json",
        etf_code, holdings, tran_date,
        has_foreign_code=True,
    )



def main():
    targets = sys.argv[1:] if len(sys.argv) > 1 else list(MEGA_ACTIVE_ETFS.keys())
    
    success, failed, unchanged = 0, [], 0
    results: dict = {}

    for i, etf_code in enumerate(targets):
        if etf_code not in MEGA_ACTIVE_ETFS:
            print(f"  [SKIP] 不支援的 ETF：{etf_code}")
            continue

        print(f"\n[{i+1}/{len(targets)}] {etf_code}")

        holdings, tran_date = fetch_holdings(etf_code)
        if holdings:
            result = update_etf_json(etf_code, holdings, tran_date)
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
    print(f"\n兆豐投信主動 ETF 更新完成 — 已更新: {success}，無變化: {unchanged}，失敗: {len(failed)}/{len(targets)}")
    if failed:
        print(f"失敗: {', '.join(failed)}")
        sys.exit(1)


if __name__ == "__main__":
    main()
