# /// script
# requires-python = ">=3.9"
# dependencies = [
#   "requests",
# ]
# ///
"""
fetch_active_etf_first_financial.py

從第一金投信官網 (fsitc.com.tw) 爬取主動型 ETF 每日持股明細，
更新 src/data/etf/{code}.json 的 topHoldings 與 holdingsHistory 欄位。

支援 ETF：
  00994A  主動第一金台股優 (Internal ID: 182)
  00408A  主動第一金優股息 (Internal ID: 183)

被動式（fetch_passive，由 run_passive_etf.py 呼叫，不寫檔）：
  00728  第一金工業30 (Internal ID: D90)
  Get_hd 的 group 1＝股票（A 代號、B 名稱、C 權重、D 股數）、group 2＝期貨（A 名稱、B 權重、C 口數、
  D 契約年月）、group 6＝債券（A ISIN、B 名稱、C 面額、E 權重）、group 4＝現金／保證金（不收）。
  期貨列沒有商品代碼，用名稱對照 FUTURES_PRODUCT。PASSIVE_ETFS 另列海外股、債券型。
"""

import json
import sys
import time
from datetime import date, datetime
from etf_utils import create_session, write_github_output, write_holdings_update, classify_holding_code
from etf_utils import clean_holding_name, futures_holding, parse_number
from pathlib import Path
from typing import Optional, List, Dict, Any

try:
    import requests
except ImportError:
    print("缺少依賴，請先執行：uv add requests")
    sys.exit(1)

REPO_ROOT = Path(__file__).parent.parent
ETF_DATA_DIR = REPO_ROOT / "src/data/etf"

API_URL = "https://www.fsitc.com.tw/WebAPI.aspx/Get_hd"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Content-Type": "application/json; charset=utf-8",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "X-Requested-With": "XMLHttpRequest",
}

# 第一金投信主動型 ETF 代號與內部 ID 映射
FIRST_FINANCIAL_ACTIVE_ETFS = {
    "00994A": "182",  # 主動第一金台股優
    "00408A": "183",  # 主動第一金優股息（官網 cNo=183；2026-10-01 對過 CMoney 9/29 持股股數一致）
}

# 被動式 ETF（run_passive_etf.py 使用）：代號 → 官網編號
# 編號取自官網首頁基金淨值表的 FundDetail.aspx?ID=…
PASSIVE_ETFS = {
    "00728": "D90",   # 第一金工業30
    "00910": "167",   # 第一金太空衛星（海外股＋美股指數期貨）
    "00981B": "177",  # 第一金優選非投債
}
# 持股標海外收盤日的被動式（比台股晚一個交易日）：run_passive_etf.py 據此把應有日期往前一天。
# 官網 sdate 本身就與 CMoney 舊資料同一套標法（00981B sdate 12-03 的面額與權重逐筆等於 CMoney 12-03），不換算。
PASSIVE_LAGGED = {"00910", "00981B"}

# 期貨名稱 → 商品代碼（官網期貨列不給代碼）。遇到沒列的名稱會告警並略過該列，看到再補。
FUTURES_PRODUCT = {
    "台股期貨": "TX",
    "台指期貨": "TX",
    "美國那斯達克100期貨": "NQ",
    "美國標普500期貨": "ES",
    "美國道瓊期貨": "YM",
}

session = create_session()


def fetch_holdings(etf_code: str) -> tuple:
    """
    回傳 (holdings, tran_date_str)
    holdings: [{"name": ..., "weight": ..., "code": ..., "shares": ...}, ...]
    tran_date_str: "2026-04-30" 或 None
    """
    fund_id = FIRST_FINANCIAL_ACTIVE_ETFS.get(etf_code)
    if not fund_id:
        print(f"  [ERROR] 未知的 ETF 代號: {etf_code}")
        return [], None

    print(f"  抓取 {etf_code} (ID: {fund_id}) 的持股資料...")

    payload = {
        "pStrFundID": fund_id,
        "pStrDate": ""  # 空字串表示抓取最新
    }

    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            resp = session.post(API_URL, json=payload, headers=HEADERS, timeout=45)
            resp.raise_for_status()

            result = resp.json()
            data_str = result.get("d")
            if not data_str:
                print(f"  [WARN] API 未回傳資料內容（第 {attempt}/{max_attempts} 次）")
                if attempt < max_attempts:
                    time.sleep(attempt * 10)
                    continue
                return [], None

            raw_holdings = json.loads(data_str)
            if not raw_holdings:
                print(f"  [WARN] 持股清單為空（第 {attempt}/{max_attempts} 次）")
                if attempt < max_attempts:
                    time.sleep(attempt * 10)
                    continue
                return [], None

            holdings = []
            tran_date = None

            for item in raw_holdings:
                if item.get("group") != "1":
                    continue

                if not tran_date:
                    tran_date = item.get("sdate")

                code = item.get("A", "").strip()
                name = item.get("B", "").strip().replace(" ", "")
                weight_str = item.get("C", "0")
                shares_str = item.get("D", "0").replace(",", "")

                try:
                    weight = round(float(weight_str), 2)
                    shares = int(float(shares_str))
                except (ValueError, TypeError):
                    continue

                if weight <= 0 and shares <= 0:
                    continue

                entry = {
                    "name": name,
                    "weight": weight,
                    "shares": shares if shares > 0 else None,
                }

                tw_code, foreign_code = classify_holding_code(code, entry["name"])
                if tw_code:
                    entry["code"] = tw_code
                elif foreign_code:
                    entry["foreignCode"] = foreign_code

                holdings.append(entry)

            return holdings, tran_date

        except Exception as e:
            print(f"  [ERROR] 抓取失敗: {e}（第 {attempt}/{max_attempts} 次）")
            if attempt < max_attempts:
                time.sleep(attempt * 10)

    return [], None


def fetch_passive(etf_code: str) -> tuple:
    """被動式：回傳 (holdings, 持股日 YYYY-MM-DD)；抓不到回 ([], None)。"""
    fund_id = PASSIVE_ETFS.get(etf_code)
    if not fund_id:
        print(f"  [ERROR] 不支援的被動式 ETF：{etf_code}")
        return [], None
    try:
        resp = session.post(API_URL, json={"pStrFundID": fund_id, "pStrDate": ""}, headers=HEADERS, timeout=45)
        resp.raise_for_status()
        rows = json.loads(resp.json().get("d") or "[]")
    except Exception as e:
        print(f"  [ERROR] {etf_code} 抓取失敗：{e}")
        return [], None

    holdings: list = []
    holdings_date = next((r.get("sdate") for r in rows if r.get("sdate")), None)
    for item in rows:
        group = item.get("group")
        if group == "1":
            weight, shares = parse_number(item.get("C")), parse_number(item.get("D"))
            if weight is None or round(weight, 2) <= 0:
                continue
            # 官網名稱尾端會帶「*」（愛普*），和聯邦、華南一樣去掉
            entry: dict = {"name": clean_holding_name(item.get("B")),
                           "weight": round(weight, 2),
                           "shares": int(shares) if shares is not None else None}
            tw_code, foreign_code = classify_holding_code(item.get("A"), entry["name"])
            if tw_code:
                entry["code"] = tw_code
            elif foreign_code:
                entry["foreignCode"] = foreign_code
            holdings.append(entry)
        elif group == "2":
            name = clean_holding_name(item.get("A"))
            # 商品代碼查不到時代碼只剩年月、看不懂會告警：名稱要加進 FUTURES_PRODUCT
            h = futures_holding(etf_code, name, parse_number(item.get("B")), parse_number(item.get("C")),
                                f"{str(item.get('D', '')).strip()}{FUTURES_PRODUCT.get(name, '')}")
            if h:
                holdings.append(h)
        elif group == "6":   # 債券：A＝ISIN、B＝名稱、C＝面額、D＝市值、E＝權重
            weight, face = parse_number(item.get("E")), parse_number(item.get("C"))
            if weight is None or round(weight, 2) <= 0:
                continue
            entry = {"name": clean_holding_name(item.get("B")), "weight": round(weight, 2),
                     "shares": int(round(face)) if face is not None else None}
            isin = str(item.get("A") or "").strip()
            if isin:
                entry["foreignCode"] = isin
            holdings.append(entry)
    if not holdings:
        return [], None
    return holdings, holdings_date


def update_etf_json(etf_code: str, holdings: list, tran_date: Optional[str]) -> bool:
    return write_holdings_update(
        ETF_DATA_DIR / f"{etf_code}.json",
        etf_code, holdings, tran_date,
        has_foreign_code=True,
    )



def main():
    targets = sys.argv[1:] if len(sys.argv) > 1 else list(FIRST_FINANCIAL_ACTIVE_ETFS.keys())
    
    success, failed, unchanged = 0, [], 0
    results: dict = {}

    for i, etf_code in enumerate(targets):
        if etf_code not in FIRST_FINANCIAL_ACTIVE_ETFS:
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
    print(f"\n第一金投信主動 ETF 更新完成 — 已更新: {success}，無變化: {unchanged}，失敗: {len(failed)}/{len(targets)}")
    if failed:
        print(f"失敗: {', '.join(failed)}")
        sys.exit(1)


if __name__ == "__main__":
    main()
