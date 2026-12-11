# /// script
# requires-python = ">=3.9"
# dependencies = [
#   "requests",
#   "beautifulsoup4",
# ]
# ///
"""
fetch_active_etf_unipres.py

從統一投信官網 (ezmoney.com.tw) 爬取主動型 ETF 每日持股明細，
更新 src/data/etf/{code}.json 的 topHoldings 與 holdingsHistory 欄位。

支援 ETF：
  00981A (fundCode=49YTW) 主動統一台股增長
  00988A (fundCode=61YTW) 主動統一全球創新
  00403A (fundCode=63YTW) 主動統一升級50

被動式（fetch_passive，由 run_passive_etf.py 呼叫，不寫檔）：
  00939 (fundCode=46YTW) 統一台灣高息動能，以及 PASSIVE_ETFS 列的海外股、債券型
  同一頁 DataAsset：AssetCode ST＝股票、BD＝債券（DetailCode 是 ISIN、Share 是面額）、
  GD＝期貨（DetailCode 商品代碼、MTH「2026/12」、Position B／S、Share 口數）；
  CASH、GDM、RP、APAR 等非持股不收。

用法：
    uv run etf_Crawler/fetch_active_etf_unipres.py          # 更新全部
    uv run etf_Crawler/fetch_active_etf_unipres.py 00981A   # 更新指定
"""

import json
import sys
import html as html_module
import time
from datetime import date
from etf_utils import classify_holding_code, create_session, write_github_output, write_holdings_update
from etf_utils import clean_holding_name, futures_holding, parse_number
from pathlib import Path
from typing import Optional

try:
    import requests
    import urllib3
    from bs4 import BeautifulSoup
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
except ImportError:
    print("缺少依賴，請先執行：uv add requests beautifulsoup4")
    sys.exit(1)

REPO_ROOT = Path(__file__).parent.parent
ETF_DATA_DIR = REPO_ROOT / "src/data/etf"

BASE_URL = "https://www.ezmoney.com.tw/ETF/Fund/Info"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-TW,zh;q=0.9",
}

# 統一投信主動型 ETF 對照表：ETF代號 → ezmoney fundCode
UNIPRES_ACTIVE_ETFS = {
    "00981A": "49YTW",
    "00988A": "61YTW",
    "00403A": "63YTW",
}

# 被動式 ETF（run_passive_etf.py 使用）：代號 → 官網編號
# 編號：https://www.ezmoney.com.tw/ETF/ 清單裡各檔連結的 fundCode
PASSIVE_ETFS = {
    "00939": "46YTW",   # 統一台灣高息動能
    "00757": "36YTW",   # 統一FANG+（美股，代號 AMZN US）
    "009811": "50YTW",  # 統一美國50
    "00931B": "44YTW",  # 統一美債20年
}
# 持股標海外收盤日的被動式（比台股晚一個交易日）：run_passive_etf.py 據此把應有日期往前一天。
# 官網 TranDate 本身就是海外收盤日（2026-12-11 抓到 12-09，台股型是 12-10），不換算。
PASSIVE_LAGGED = {"00757", "009811", "00931B"}

_passive_session: Optional[requests.Session] = None


def fetch_passive(etf_code: str) -> tuple:
    """被動式：回傳 (holdings, 持股日 YYYY-MM-DD)；抓不到回 ([], None)。"""
    global _passive_session
    fund_code = PASSIVE_ETFS.get(etf_code)
    if not fund_code:
        print(f"  [ERROR] 不支援的被動式 ETF：{etf_code}")
        return [], None
    if _passive_session is None:
        _passive_session = create_session()
    url = f"{BASE_URL}?fundCode={fund_code}&tabName=asset"
    try:
        resp = _passive_session.get(url, headers=HEADERS, timeout=45, verify=False)
        resp.raise_for_status()
        elem = BeautifulSoup(resp.text, "html.parser").find(id="DataAsset")
        if not elem:
            print(f"  [ERROR] {etf_code} 找不到 DataAsset（HTTP {resp.status_code}）")
            return [], None
        assets: list = json.loads(html_module.unescape(elem.get("data-content", "")))
    except Exception as e:
        print(f"  [ERROR] {etf_code} 抓取失敗：{e}")
        return [], None

    blocks = {a.get("AssetCode"): a.get("Details") or [] for a in assets}
    holdings: list = []
    holdings_date = None
    for d in blocks.get("ST", []) + blocks.get("BD", []):
        holdings_date = holdings_date or str(d.get("TranDate", ""))[:10] or None
        weight, shares = parse_number(d.get("NavRate")), parse_number(d.get("Share"))
        if weight is None or round(weight, 2) <= 0:
            continue
        entry: dict = {"name": clean_holding_name(d.get("DetailName")), "weight": round(weight, 2),
                       "shares": int(round(shares)) if shares is not None else None}
        tw_code, foreign_code = classify_holding_code(d.get("DetailCode"), entry["name"])
        if tw_code:
            entry["code"] = tw_code
        elif foreign_code:
            entry["foreignCode"] = foreign_code
        holdings.append(entry)

    for d in blocks.get("GD", []):
        holdings_date = holdings_date or str(d.get("TranDate", ""))[:10] or None
        product = str(d.get("DetailCode", "")).strip().upper()
        ym = str(d.get("MTH", "")).replace("/", "").strip()
        lots = parse_number(d.get("Share"))
        if lots is not None and d.get("Position") == "S":   # 官網用 Position=S 標空單，口數本身不帶負號
            lots = -abs(lots)
        h = futures_holding(etf_code, d.get("DetailName"), parse_number(d.get("NavRate")), lots, f"{ym}{product}")
        if h:
            holdings.append(h)
    if not holdings:
        return [], None
    return holdings, holdings_date


def fetch_holdings(session: requests.Session, etf_code: str, fund_code: str) -> tuple:
    """
    回傳 (holdings, tran_date_str)
    holdings: [{"name": ..., "weight": ..., "code": ...}, ...]
    tran_date_str: "2026-04-08" 或 None
    """
    url = f"{BASE_URL}?fundCode={fund_code}&tabName=asset"
    print(f"  抓取 {url}")

    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            resp = session.get(url, headers=HEADERS, timeout=45, verify=False)
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "html.parser")

            elem = soup.find(id="DataAsset")
            if not elem:
                print(f"  [WARN] 找不到 DataAsset 元素（第 {attempt}/{max_attempts} 次）")
                print(f"  [DEBUG] HTTP {resp.status_code}, Content-Type: {resp.headers.get('Content-Type', '')}")
                print(f"  [DEBUG] Response (前500字):\n{resp.text[:500]}")
                if attempt < max_attempts:
                    wait = attempt * 10
                    print(f"  [RETRY] {wait} 秒後重試...")
                    time.sleep(wait)
                    session.get(BASE_URL, headers=HEADERS, timeout=45, verify=False)
                    continue
                return [], None

            raw = html_module.unescape(elem.get("data-content", ""))
            asset_data: list[dict] = json.loads(raw)

            # 找股票資產區塊
            stock_block = next((a for a in asset_data if a.get("AssetCode") == "ST"), None)
            if not stock_block or not stock_block.get("Details"):
                print(f"  [WARN] 無股票持股資料")
                return [], None

            details = stock_block["Details"]
            tran_date = details[0].get("TranDate", "")[:10] if details else None

            holdings = []
            for d in details:
                code_raw = str(d.get("DetailCode", "")).strip()
                name = str(d.get("DetailName", "")).strip()
                weight = d.get("NavRate")
                shares = d.get("Share")

                if weight is None:
                    continue
                try:
                    weight = round(float(weight), 2)
                except (ValueError, TypeError):
                    continue
                if weight <= 0:
                    continue

                entry: dict = {
                    "name": name,
                    "weight": weight,
                    "shares": int(shares) if shares is not None else None
                }
                tw_code, foreign_code = classify_holding_code(code_raw, entry["name"])
                if tw_code:
                    entry["code"] = tw_code
                elif foreign_code:
                    entry["foreignCode"] = foreign_code

                holdings.append(entry)

            return holdings, tran_date

        except Exception as e:
            print(f"  [ERROR] 抓取失敗: {e}（第 {attempt}/{max_attempts} 次）")
            if attempt < max_attempts:
                wait = attempt * 10
                print(f"  [RETRY] {wait} 秒後重試...")
                time.sleep(wait)
                session.get(BASE_URL, headers=HEADERS, timeout=45, verify=False)

    return [], None


def update_etf_json(etf_code: str, holdings: list, tran_date: Optional[str]) -> bool:
    return write_holdings_update(
        ETF_DATA_DIR / f"{etf_code}.json",
        etf_code, holdings, tran_date,
        has_foreign_code=True,
    )



def main():
    targets = sys.argv[1:] if len(sys.argv) > 1 else list(UNIPRES_ACTIVE_ETFS.keys())
    unknown = [t for t in targets if t not in UNIPRES_ACTIVE_ETFS]
    if unknown:
        print(f"[ERROR] 不支援的 ETF：{', '.join(unknown)}")
        print(f"支援清單：{', '.join(UNIPRES_ACTIVE_ETFS.keys())}")
        sys.exit(1)

    session = create_session()
    success, failed, unchanged = 0, [], 0
    results: dict = {}

    for i, etf_code in enumerate(targets):
        fund_code = UNIPRES_ACTIVE_ETFS[etf_code]
        print(f"\n[{i+1}/{len(targets)}] {etf_code} (fundCode={fund_code})")

        holdings, tran_date = fetch_holdings(session, etf_code, fund_code)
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
    print(f"\n統一投信主動 ETF 更新完成 — 已更新: {success}，無變化: {unchanged}，失敗: {len(failed)}/{len(targets)}")
    if failed:
        print(f"失敗: {', '.join(failed)}")
        sys.exit(1)


if __name__ == "__main__":
    main()
