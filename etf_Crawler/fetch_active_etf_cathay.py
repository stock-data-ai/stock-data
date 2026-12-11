# /// script
# requires-python = ">=3.9"
# dependencies = [
#   "requests",
# ]
# ///
"""
fetch_active_etf_cathay.py

從國泰投信官網 API 爬取主動型 ETF 每日持股明細，
更新 src/data/etf/{code}.json 的 topHoldings 與 holdingsHistory 欄位。
另有被動式入口 fetch_passive()（PASSIVE_ETFS，由 run_passive_etf.py 呼叫，股票＋期貨）。

支援 ETF：
  主動式 00400A (fundCode=EA) 國泰台股動能高息主動式ETF基金
  被動式 見 PASSIVE_ETFS

API：GET https://cwapi.cathaysite.com.tw/api/ETF/GetIndexStockWeights?fundCode={fundCode}（主動式）
     被動式走 GetETFAssets／GetETFDetailStockList／GetETFDetailFutureList，見 fetch_passive

用法：
    uv run etf_Crawler/fetch_active_etf_cathay.py                   # 更新全部
    uv run etf_Crawler/fetch_active_etf_cathay.py 00400A            # 更新指定
"""

import json
import sys
import time
from datetime import date
from etf_utils import create_session, write_github_output, write_holdings_update, classify_holding_code
from etf_utils import clean_holding_name, futures_holding, parse_number
from pathlib import Path
from typing import Optional

try:
    import requests
except ImportError:
    print("缺少依賴，請先執行：uv add requests")
    sys.exit(1)

REPO_ROOT = Path(__file__).parent.parent
ETF_DATA_DIR = REPO_ROOT / "src/data/etf"

API_BASE = "https://cwapi.cathaysite.com.tw/api/ETF/GetIndexStockWeights"
# 權重那支沒有股數；官網「持股權重概覽」（?tab=etf3）的股數來自這支，必須帶 searchDate，
# 不帶回「查無資料」。日期用 GetIndexStockWeights 回的那天，兩邊才是同一份。
SHARES_API = "https://cwapi.cathaysite.com.tw/api/ETF/GetETFDetailStockList"
BASE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.cathaysite.com.tw/",
}

# 國泰投信主動型 ETF 對照表：ETF代號 → fundCode
CATHAY_ACTIVE_ETFS = {
    "00400A": "EA",  # 國泰台股動能高息主動式ETF基金
}

session = create_session()


def _fetch_shares(fund_code: str, raw_date: str) -> dict:
    """{代號: 股數}。抓不到回空 dict——只少了股數，權重照寫，不讓整檔失敗。

    2026-10-01 以前只抓權重，00400A 換到官網來源的第一天 shares 全是空的，
    加減碼股數整批變 0（CMoney 那段時間是有股數的）。
    """
    try:
        resp = session.get(SHARES_API, params={"fundCode": fund_code, "searchDate": raw_date},
                           headers=BASE_HEADERS, timeout=45)
        resp.raise_for_status()
        data = resp.json()
        out = {}
        for r in data.get("result") or []:
            code = str(r.get("stockCode", "")).strip()
            try:
                out[code] = int(str(r.get("volumn", "")).replace(",", ""))
            except ValueError:
                continue
        if not out:
            print(f"  [WARN] 股數 API 無資料（{data.get('returnMessage')}），本次只有權重")
        return out
    except Exception as e:                                     # noqa: BLE001
        print(f"  [WARN] 股數 API 失敗（{e}），本次只有權重")
        return {}


def fetch_holdings(etf_code: str, fund_code: str) -> tuple:
    """
    回傳 (holdings, date_str)
    holdings: [{"name": ..., "weight": ..., "code": ...}, ...]
    date_str: "2026-05-12" 或 None
    """
    url = f"{API_BASE}?fundCode={fund_code}"
    print(f"  抓取 {url}")

    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            resp = session.get(url, headers=BASE_HEADERS, timeout=45)
            resp.raise_for_status()
            data = resp.json()

            if not data.get("success"):
                print(f"  [WARN] API 回應失敗: {data.get('returnMessage')}（第 {attempt}/{max_attempts} 次）")
                if attempt < max_attempts:
                    time.sleep(attempt * 10)
                    continue
                return [], None

            result = data.get("result", {})
            stocks = result.get("stockWeights", [])
            if not stocks:
                print(f"  [WARN] 無持股資料（第 {attempt}/{max_attempts} 次）")
                if attempt < max_attempts:
                    time.sleep(attempt * 10)
                    continue
                return [], None

            raw_date = result.get("date", "")
            tran_date = raw_date.replace("/", "-") if raw_date else None

            shares_map = _fetch_shares(fund_code, raw_date) if raw_date else {}

            holdings = []
            for s in stocks:
                code_raw = str(s.get("stockCode", "")).strip()
                name = clean_holding_name(str(s.get("stockName", "")))
                weight_raw = s.get("weights")

                if weight_raw is None:
                    continue
                try:
                    weight = round(float(weight_raw), 2)
                except (ValueError, TypeError):
                    continue
                if weight <= 0:
                    continue

                entry: dict = {"name": name, "weight": weight}
                if code_raw in shares_map:
                    entry["shares"] = shares_map[code_raw]
                tw_code, _ = classify_holding_code(code_raw, entry["name"])  # 只收台股
                if tw_code:
                    entry["code"] = tw_code

                holdings.append(entry)

            return holdings, tran_date

        except Exception as e:
            print(f"  [ERROR] 抓取失敗: {e}（第 {attempt}/{max_attempts} 次）")
            if attempt < max_attempts:
                time.sleep(attempt * 10)

    return [], None


# ─── 被動式 ────────────────────────────────────────────────────────────────────
# 被動式 ETF（run_passive_etf.py 使用）：代號 → 官網 fundCode
PASSIVE_ETFS = {
    "00701": "AD",  # 國泰股利精選30
    "00878": "CN",  # 國泰永續高股息
    "00881": "CR",  # 國泰台灣5G+
    "00922": "DO",  # 國泰台灣領袖50
}
DETAIL_API = "https://cwapi.cathaysite.com.tw/api/ETF/"
PASSIVE_GAP = 1.6  # 同站兩次請求間隔（秒）


def _passive_get(endpoint: str, **params):
    """官網 cwapi 的 result；失敗（success=false，如「查無資料」）回 None。"""
    resp = session.get(DETAIL_API + endpoint, params=params, headers=BASE_HEADERS, timeout=45)
    resp.raise_for_status()
    time.sleep(PASSIVE_GAP)
    data = resp.json()
    return data.get("result") if data.get("success") else None


def fetch_passive(etf_code: str) -> tuple:
    """被動式：回傳 (holdings, 持股日 YYYY-MM-DD)；抓不到回 ([], None)。

    主動式用的 GetIndexStockWeights 只有股票權重、沒有期貨與股數，被動式改用
    官網「持股權重概覽」的明細：GetETFAssets.preDate＝最新淨值日（持股日），再帶這天
    （YYYY/MM/DD，必帶，不帶回「查無資料」）查股票 GetETFDetailStockList 與期貨
    GetETFDetailFutureList。現金、保證金（GetETFDetailBalList）不抓。
    """
    fund_code = PASSIVE_ETFS[etf_code]
    raw_date = (_passive_get("GetETFAssets", fundCode=fund_code) or {}).get("preDate")
    if not raw_date:
        print(f"  [WARN] {etf_code} 官網沒有淨值日")
        return [], None

    holdings = []
    for s in _passive_get("GetETFDetailStockList", fundCode=fund_code, searchDate=raw_date) or []:
        weight = round(parse_number(s.get("weights")) or 0, 2)
        if weight <= 0:
            continue
        name = clean_holding_name(str(s.get("stockName", "")))
        entry: dict = {"name": name, "weight": weight}
        shares = parse_number(s.get("volumn"))
        if shares is not None:
            entry["shares"] = int(shares)
        tw_code, foreign_code = classify_holding_code(str(s.get("stockCode", "")).strip(), name)
        if tw_code:
            entry["code"] = tw_code
        elif foreign_code:
            entry["foreignCode"] = foreign_code
        holdings.append(entry)

    for f in _passive_get("GetETFDetailFutureList", fundCode=fund_code, searchDate=raw_date) or []:
        h = futures_holding(etf_code, f.get("ftName"), parse_number(f.get("ntMkval")), parse_number(f.get("volumn")),
                            f"{str(f.get('ftDate') or '').replace('/', '')}{str(f.get('ftNo', '')).strip()}")
        if h:
            holdings.append(h)

    holdings.sort(key=lambda h: h["weight"], reverse=True)
    return holdings, raw_date.replace("/", "-")


def update_etf_json(etf_code: str, holdings: list, tran_date: Optional[str]) -> bool:
    return write_holdings_update(
        ETF_DATA_DIR / f"{etf_code}.json",
        etf_code, holdings, tran_date,
    )



def main():
    targets = sys.argv[1:] if len(sys.argv) > 1 else list(CATHAY_ACTIVE_ETFS.keys())
    unknown = [t for t in targets if t not in CATHAY_ACTIVE_ETFS]
    if unknown:
        print(f"[ERROR] 不支援的 ETF：{', '.join(unknown)}")
        print(f"支援清單：{', '.join(CATHAY_ACTIVE_ETFS.keys())}")
        sys.exit(1)

    success, failed, unchanged = 0, [], 0
    results: dict = {}

    for i, etf_code in enumerate(targets):
        fund_code = CATHAY_ACTIVE_ETFS[etf_code]
        print(f"\n[{i+1}/{len(targets)}] {etf_code} (fundCode={fund_code})")

        holdings, tran_date = fetch_holdings(etf_code, fund_code)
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
    print(f"\n國泰投信主動 ETF 更新完成 — 已更新: {success}，無變化: {unchanged}，失敗: {len(failed)}/{len(targets)}")
    if failed:
        print(f"失敗: {', '.join(failed)}")
        sys.exit(1)


if __name__ == "__main__":
    main()
