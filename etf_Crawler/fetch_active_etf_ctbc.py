# /// script
# requires-python = ">=3.9"
# dependencies = [
#   "requests",
# ]
# ///
"""
fetch_active_etf_ctbc.py

從中國信託投信官網 API 爬取主動型 ETF 每日持股明細，
更新 src/data/etf/{code}.json 的 topHoldings 與 holdingsHistory 欄位。

原理：
  網站使用 Vue SPA，資料來自後端 REST API (ctbcinvestments.com.tw/API)。
  先呼叫 home/AuthToken 取得 session token，
  再呼叫 etf/ETFHoldingWeight 取得持股清單。

被動式另有入口 fetch_passive()（PASSIVE_ETFS，由 run_passive_etf.py 呼叫）：同一支
ETFHoldingWeight，取 STOCK 與 FUTURE 段（股票＋期貨），token 一次執行只取一次。

支援 ETF（主動式；被動式見 PASSIVE_ETFS）：
  00406A  中國信託台灣收益成長主動式ETF基金
  00983A  中國信託ARK創新主動式ETF基金
  00995A  中國信託台灣卓越成長主動式ETF基金

用法：
    uv run etf_Crawler/fetch_active_etf_ctbc.py          # 更新全部
    uv run etf_Crawler/fetch_active_etf_ctbc.py 00406A   # 更新指定
"""

import json
import sys
import time
from etf_utils import create_session, write_github_output, write_holdings_update, classify_holding_code
from etf_utils import futures_holding, parse_number
from finance_tools.core.timezone import taipei_today  # noqa: E402
from pathlib import Path
from typing import Optional

try:
    import requests
except ImportError:
    print("缺少依賴，請先執行：uv add requests")
    sys.exit(1)

REPO_ROOT = Path(__file__).parent.parent
ETF_DATA_DIR = REPO_ROOT / "src/data/etf"

API_BASE = "https://www.ctbcinvestments.com.tw/API"
INITIAL_TOKEN = "www.ctbcinvestments.com.tw"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Content-Type": "application/json; charset=utf-8",
    "Referer": "https://www.ctbcinvestments.com.tw/",
    "Origin": "https://www.ctbcinvestments.com.tw",
}

# 中信投信主動型 ETF 清單：{ETF代號: FID}
# FID 可由 etf/ETFList API 查得
CTBC_ACTIVE_ETFS = {
    "00406A": "E0038",  # 中國信託台灣收益成長主動式ETF基金
    "00983A": "E0034",  # 中國信託ARK創新主動式ETF基金
    "00995A": "E0036",  # 中國信託台灣卓越成長主動式ETF基金
}

session = create_session()


def _get_auth_token() -> Optional[str]:
    """呼叫 home/AuthToken 取得 session token。"""
    url = f"{API_BASE}/home/AuthToken"
    try:
        resp = session.post(
            url,
            params={"token": INITIAL_TOKEN},
            json={"token": INITIAL_TOKEN},
            headers=HEADERS,
            timeout=45,
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("ResultCode") == 0:
            return data["Data"]["token"]
        print(f"  [WARN] AuthToken 回傳錯誤: {data.get('ResultMsg')}")
        return None
    except Exception as e:
        print(f"  [ERROR] 取得 token 失敗: {e}")
        return None


def fetch_holdings(etf_code: str, fid: str, token: str) -> tuple:
    """
    呼叫 etf/ETFHoldingWeight API，回傳 (holdings, data_date)。
    holdings: [{"name": ..., "weight": ..., "code": ..., "shares": ...}, ...]
    data_date: "2026-04-09" 或 None
    """
    query_date = taipei_today().isoformat()
    url = f"{API_BASE}/etf/ETFHoldingWeight"

    print(f"  抓取 {url}  FID={fid}  StartDate={query_date}")

    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            resp = session.post(
                url,
                params={"token": token},
                json={"token": token, "FID": fid, "StartDate": query_date},
                headers=HEADERS,
                timeout=45,
            )
            resp.raise_for_status()
            result = resp.json()

            if result.get("ResultCode") != 0:
                print(f"  [WARN] API 錯誤: {result.get('ResultMsg')}（第 {attempt}/{max_attempts} 次）")
                if attempt < max_attempts:
                    time.sleep(attempt * 10)
                    continue
                return [], None

            api_data = result["Data"]

            fund_assets = api_data.get("FundAssets", [])
            data_date: Optional[str] = None
            if fund_assets:
                raw_dt = fund_assets[0].get("NAV_DT", "")
                if "T" in raw_dt:
                    data_date = raw_dt.split("T")[0]
                elif "/" in raw_dt:
                    data_date = raw_dt.replace("/", "-")
                else:
                    data_date = raw_dt or None

            holdings = []
            for section in api_data.get("FundAssetsDetail", []):
                if section.get("Code") != "STOCK":
                    continue
                for item in section.get("Data", []):
                    code_raw = str(item.get("code_", "")).strip()
                    name = str(item.get("name_", "")).strip()
                    weight_str = str(item.get("weights_", "")).replace(",", "").strip()
                    qty_str = str(item.get("qty_", "")).replace(",", "").strip()

                    try:
                        weight = round(float(weight_str), 2)
                    except (ValueError, TypeError):
                        continue
                    if weight <= 0:
                        continue

                    try:
                        shares = int(float(qty_str)) if qty_str and qty_str != "0.00" else None
                    except (ValueError, TypeError):
                        shares = None

                    entry: dict = {"name": name, "weight": weight, "shares": shares}

                    tw_code, foreign_code = classify_holding_code(code_raw, entry["name"])
                    if tw_code:
                        entry["code"] = tw_code
                    elif foreign_code:
                        entry["foreignCode"] = foreign_code

                    holdings.append(entry)

            if not holdings:
                print(f"  [WARN] 無股票持股資料（第 {attempt}/{max_attempts} 次）")
                if attempt < max_attempts:
                    time.sleep(attempt * 10)
                    continue
                return [], data_date

            holdings.sort(key=lambda h: h["weight"], reverse=True)
            return holdings, data_date

        except Exception as e:
            print(f"  [ERROR] 抓取失敗: {e}（第 {attempt}/{max_attempts} 次）")
            if attempt < max_attempts:
                time.sleep(attempt * 10)

    return [], None

# ─── 被動式 ────────────────────────────────────────────────────────────────────
# 被動式 ETF（run_passive_etf.py 使用）：代號 → 官網 FID
PASSIVE_ETFS = {
    "00891": "E0017",  # 中信關鍵半導體
    "00894": "E0018",  # 中信小資高價30
    "00896": "E0019",  # 中信綠能及電動車
    "00912": "E0021",  # 中信臺灣智慧50
    "00934": "E0024",  # 中信成長高股息
}
# 中信曾因請求太多暫時封鎖：token 一次執行只取一次，每次請求後至少等這麼久（秒）
PASSIVE_GAP = 2.5
_passive_token: Optional[str] = None


def fetch_passive(etf_code: str) -> tuple:
    """被動式：回傳 (holdings, 持股日 YYYY-MM-DD)；抓不到回 ([], None)。

    同一支 ETFHoldingWeight（一次請求、不重試）。Data.FundAssets[0].NAV_DT＝持股日；
    FundAssetsDetail 依 Code 分段，只取 STOCK（code_／name_／qty_ 股數／weights_）與
    FUTURE（code_ 商品代碼、ym_ 契約年月、qty_ 口數、weights_ 曝險%）；CASH、MARGIN 等不抓。
    """
    global _passive_token
    if _passive_token is None:
        _passive_token = _get_auth_token() or ""
        time.sleep(PASSIVE_GAP)
    if not _passive_token:
        print("  [ERROR] 無法取得中信 token")
        return [], None

    resp = session.post(
        f"{API_BASE}/etf/ETFHoldingWeight",
        params={"token": _passive_token},
        json={"token": _passive_token, "FID": PASSIVE_ETFS[etf_code], "StartDate": taipei_today().isoformat()},
        headers=HEADERS,
        timeout=45,
    )
    resp.raise_for_status()
    time.sleep(PASSIVE_GAP)
    result = resp.json()
    if result.get("ResultCode") != 0:
        print(f"  [WARN] {etf_code} API 錯誤: {result.get('ResultMsg')}")
        return [], None
    api_data = result.get("Data") or {}

    fund_assets = api_data.get("FundAssets") or []
    raw_dt = str(fund_assets[0].get("NAV_DT") or "") if fund_assets else ""
    holdings_date = raw_dt.split("T")[0].replace("/", "-") or None

    holdings = []
    for section in api_data.get("FundAssetsDetail") or []:
        kind = section.get("Code")
        for item in section.get("Data") or []:
            name = str(item.get("name_", "")).strip()
            weight = parse_number(item.get("weights_")) or 0
            qty = parse_number(item.get("qty_"))
            if kind == "STOCK":
                if round(weight, 2) <= 0:
                    continue
                entry: dict = {"name": name, "weight": round(weight, 2)}
                if qty:
                    entry["shares"] = int(qty)
                tw_code, foreign_code = classify_holding_code(str(item.get("code_", "")).strip(), name)
                if tw_code:
                    entry["code"] = tw_code
                elif foreign_code:
                    entry["foreignCode"] = foreign_code
                holdings.append(entry)
            elif kind == "FUTURE":
                h = futures_holding(etf_code, name, weight, qty,
                                    f"{str(item.get('ym_') or '').strip()}{str(item.get('code_') or '').strip()}")
                if h:
                    holdings.append(h)

    holdings.sort(key=lambda h: h["weight"], reverse=True)
    return holdings, holdings_date


def update_etf_json(etf_code: str, holdings: list, tran_date: Optional[str]) -> bool:
    return write_holdings_update(
        ETF_DATA_DIR / f"{etf_code}.json",
        etf_code, holdings, tran_date,
        has_foreign_code=True,
    )



def main():
    targets = sys.argv[1:] if len(sys.argv) > 1 else list(CTBC_ACTIVE_ETFS)
    unknown = [t for t in targets if t not in CTBC_ACTIVE_ETFS]
    if unknown:
        print(f"[ERROR] 不支援的 ETF：{', '.join(unknown)}")
        print(f"支援清單：{', '.join(CTBC_ACTIVE_ETFS)}")
        sys.exit(1)

    print("取得中信投信 API token …")
    token = _get_auth_token()
    if not token:
        print("[ERROR] 無法取得 token，終止")
        sys.exit(1)
    print(f"  token 取得成功")

    success, failed, unchanged = 0, [], 0
    results: dict = {}

    for i, etf_code in enumerate(targets):
        fid = CTBC_ACTIVE_ETFS[etf_code]
        print(f"\n[{i+1}/{len(targets)}] {etf_code}  (FID={fid})")

        holdings, data_date = fetch_holdings(etf_code, fid, token)
        if holdings:
            result = update_etf_json(etf_code, holdings, data_date)
            if result is True:
                success += 1
                results[etf_code] = ("updated", data_date or "")
            elif result == "unchanged":
                unchanged += 1
                results[etf_code] = ("unchanged", data_date or "")
            else:
                failed.append(etf_code)
                results[etf_code] = ("failed", "")
        else:
            failed.append(etf_code)
            results[etf_code] = ("failed", "")

        if i < len(targets) - 1:
            time.sleep(1)

    write_github_output(results)
    print(f"\n中信投信主動 ETF 更新完成 — 已更新: {success}，無變化: {unchanged}，失敗: {len(failed)}/{len(targets)}")
    if failed:
        print(f"失敗: {', '.join(failed)}")
        sys.exit(1)


if __name__ == "__main__":
    main()
