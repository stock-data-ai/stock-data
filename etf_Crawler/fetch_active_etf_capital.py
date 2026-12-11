# /// script
# requires-python = ">=3.9"
# dependencies = [
#   "requests",
# ]
# ///
"""
fetch_active_etf_capital.py

從群益投信官網 API 爬取主動型 ETF 每日持股明細，
更新 src/data/etf/{code}.json 的 topHoldings 與 holdingsHistory 欄位。
另有被動式入口 fetch_passive()（PASSIVE_ETFS，由 run_passive_etf.py 呼叫：台股、海外股、債券、
槓桿／反向期貨；PASSIVE_LAGGED 列海外收盤日型，給統籌程式算應有日期）。

支援 ETF（主動式；被動式見 PASSIVE_ETFS）：
  00982A (fundId=399) 群益台灣精選強棒主動式ETF基金
  00992A (fundId=500) 群益台灣科技創新主動式ETF基金
  00997A (fundId=502) 群益美國增長主動式ETF基金
  00415A (fundId=504) 群益台灣核心50主動式ETF基金

API：POST https://www.capitalfund.com.tw/CFWeb/api/etf/buyback
     Body: {"fundId": "<id>", "date": null}

用法：
    uv run etf_Crawler/fetch_active_etf_capital.py                   # 更新全部
    uv run etf_Crawler/fetch_active_etf_capital.py 00982A            # 更新指定
    uv run etf_Crawler/fetch_active_etf_capital.py 00982A 00992A     # 更新多檔
"""

import json
import re
import sys
import time
from datetime import date
from etf_utils import create_session, pcf_to_holdings_date, write_github_output, write_holdings_update, classify_holding_code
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

API_URL = "https://www.capitalfund.com.tw/CFWeb/api/etf/buyback"
BASE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Content-Type": "application/json",
}

# 群益投信主動型 ETF 對照表：ETF代號 → fundId
CAPITAL_ACTIVE_ETFS = {
    "00982A": "399",   # 群益台灣精選強棒主動式ETF基金
    "00992A": "500",   # 群益台灣科技創新主動式ETF基金
    "00997A": "502",   # 群益美國增長主動式ETF基金
    "00415A": "504",   # 群益台灣核心50主動式ETF基金
}

session = create_session()


def _parse_date(date1: str) -> Optional[str]:
    """將 '2026/4/10 上午 12:00:00' 解析為 '2026-04-10'。"""
    try:
        parts = date1.split(" ")[0].split("/")
        y, m, d = parts[0], parts[1].zfill(2), parts[2].zfill(2)
        return f"{y}-{m}-{d}"
    except Exception:
        return None

def fetch_holdings(etf_code: str, fund_id: str) -> tuple:
    """
    回傳 (holdings, tran_date_str)
    holdings: [{"name": ..., "weight": ..., "code": ..., "shares": ...}, ...]
    tran_date_str: "2026-04-10" 或 None
    """
    print(f"  抓取 {API_URL} (fundId={fund_id})")

    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            headers = {
                **BASE_HEADERS,
                "Referer": f"https://www.capitalfund.com.tw/etf/product/detail/{fund_id}/portfolio",
            }
            resp = session.post(
                API_URL,
                headers=headers,
                json={"fundId": fund_id, "date": None},
                timeout=45,
            )
            resp.raise_for_status()
            data = resp.json()

            if data.get("code") != 200:
                print(f"  [WARN] API 回應 code={data.get('code')}（第 {attempt}/{max_attempts} 次）")
                if attempt < max_attempts:
                    time.sleep(attempt * 10)
                    continue
                return [], None

            stocks = data.get("data", {}).get("stocks", [])
            if not stocks:
                print(f"  [WARN] 無持股資料（第 {attempt}/{max_attempts} 次）")
                if attempt < max_attempts:
                    time.sleep(attempt * 10)
                    continue
                return [], None

            # date1 是申購買回清單日（下一交易日），換回持股所屬交易日
            tran_date = pcf_to_holdings_date(_parse_date(stocks[0].get("date1", "")))

            holdings = []
            for s in stocks:
                code_raw = str(s.get("stocNo", "")).strip()
                name = str(s.get("stocName", "")).strip()
                weight = s.get("weight")
                shares = s.get("share")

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
                    "shares": int(shares) if shares is not None else None,
                }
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
# 被動式 ETF（run_passive_etf.py 使用）：代號 → 官網 fundId（對照來源：POST /CFWeb/api/etf/items 的 stockNo → fundNo）
PASSIVE_ETFS = {
    "00919": "195",   # 群益台灣精選高息
    "00923": "365",   # 群益台ESG低碳50
    "00927": "366",   # 群益半導體收益
    "00946": "388",   # 群益科技高息成長
    # 海外股票（含少量期貨）
    "00643": "069",   # 群益深証中小
    "00678": "093",   # 群益那斯達克生技
    "00714": "102",   # 群益道瓊美國地產
    "009824": "503",  # 群益美國科技巨頭
    # 槓桿／反向（期貨）
    "00685L": "094",  # 群益臺灣加權正2
    "00686R": "095",  # 群益臺灣加權反1
    # 債券
    "00722B": "103",  # 群益投資級電信債
    "00764B": "175",  # 群益25年美債
    "00937B": "378",  # 群益ESG投等債20+
    "00953B": "389",  # 群益優選非投等債
    "00985B": "390",  # 群益ESG投等債0-5
}
# 持股標海外收盤日的被動式（CMoney 時期就比台股晚一個交易日）。群益的 pcf.date2 本來就是海外收盤日，
# fetch_passive 不用再換算；這裡只給 run_passive_etf.py 把應有日期往前一天。
PASSIVE_LAGGED = {"00678", "00714", "009824", "00722B", "00764B", "00937B", "00953B", "00985B"}
# 海外期貨的 txEname 是英文全名（「Micro E-mini NASDAQ 100 Index Futures 202612」），沒有商品代碼；
# 台指期是「TX202612」。全名 → 代碼（與 CMoney 舊資料一致），沒列到的 futures_holding 會印警告並略過。
_FUTURES_SYMBOLS = {
    "Micro E-mini NASDAQ 100 Index Futures": "MNQ",
    "FTSE China A50 Index Futures": "CN",
}


def _futures_symbol(tx_ename) -> str:
    """txEname 去掉尾端契約年月 → 商品代碼。"""
    base = re.sub(r"\d{6}$", "", str(tx_ename or "")).strip()
    return _FUTURES_SYMBOLS.get(base, base)


def fetch_passive(etf_code: str) -> tuple:
    """被動式：回傳 (holdings, 持股日 YYYY-MM-DD)；抓不到回 ([], None)。

    同一支 buyback（一次請求、不重試：群益曾因請求太多擋 403）。data 內：
      pcf.date2＝持股日（海外型就是海外收盤日；date1 是申購買回清單日，沒有 date2 才用 pcf_to_holdings_date(date1)）
      stocks：stocNo（海外「AAPL US」）／stocName／weight／share
      bonds：bondNo（ISIN）／bondName／weight／faceValue 面額
      futures：txDesc「台指期202612」、weightRound（曝險%）、lotRound（口數）、txDate「202612」、
        txEname「TX202612」（海外是英文全名，見 _FUTURES_SYMBOLS）
      assets（保證金、現金、應收付）、rps（附買回）不抓。
    """
    fund_id = PASSIVE_ETFS[etf_code]
    headers = {**BASE_HEADERS,
               "Referer": f"https://www.capitalfund.com.tw/etf/product/detail/{fund_id}/portfolio"}
    resp = session.post(API_URL, headers=headers, json={"fundId": fund_id, "date": None}, timeout=45)
    resp.raise_for_status()
    body = resp.json()
    if body.get("code") != 200:
        print(f"  [WARN] {etf_code} API 回應 code={body.get('code')}")
        return [], None
    data = body.get("data") or {}
    pcf = data.get("pcf") or {}
    holdings_date = (str(pcf.get("date2") or "")[:10] or None) or \
        pcf_to_holdings_date(_parse_date(str(pcf.get("date1") or "").replace("-", "/")))

    holdings = []
    for s in data.get("stocks") or []:
        weight = round(parse_number(s.get("weight")) or 0, 2)
        if weight <= 0:
            continue
        name = clean_holding_name(s.get("stocName"))
        entry: dict = {"name": name, "weight": weight}
        shares = parse_number(s.get("share"))
        if shares is not None:
            entry["shares"] = int(shares)
        tw_code, foreign_code = classify_holding_code(str(s.get("stocNo", "")).strip(), name)
        if tw_code:
            entry["code"] = tw_code
        elif foreign_code:
            entry["foreignCode"] = foreign_code
        holdings.append(entry)

    for b in data.get("bonds") or []:
        weight = round(parse_number(b.get("weight")) or 0, 2)
        if weight <= 0:
            continue
        face = parse_number(b.get("faceValue"))
        entry = {"name": clean_holding_name(b.get("bondName") or b.get("bondEname")), "weight": weight,
                 "shares": int(face) if face is not None else None}
        bond_code = str(b.get("bondNo") or "").strip()
        if bond_code:
            entry["foreignCode"] = bond_code
        holdings.append(entry)

    for f in data.get("futures") or []:
        h = futures_holding(etf_code, re.sub(r"\d{6}$", "", str(f.get("txDesc") or "")),
                            parse_number(f.get("weightRound", f.get("weight"))),
                            parse_number(f.get("lotRound", f.get("lot"))),
                            f"{f.get('txDate') or ''}{_futures_symbol(f.get('txEname'))}")
        if h:
            holdings.append(h)

    holdings.sort(key=lambda h: h["weight"], reverse=True)
    return holdings, holdings_date


def update_etf_json(etf_code: str, holdings: list, tran_date: Optional[str]) -> bool:
    return write_holdings_update(
        ETF_DATA_DIR / f"{etf_code}.json",
        etf_code, holdings, tran_date,
    )



def main():
    targets = sys.argv[1:] if len(sys.argv) > 1 else list(CAPITAL_ACTIVE_ETFS.keys())
    unknown = [t for t in targets if t not in CAPITAL_ACTIVE_ETFS]
    if unknown:
        print(f"[ERROR] 不支援的 ETF：{', '.join(unknown)}")
        print(f"支援清單：{', '.join(CAPITAL_ACTIVE_ETFS.keys())}")
        sys.exit(1)

    success, failed, unchanged = 0, [], 0
    results: dict = {}

    for i, etf_code in enumerate(targets):
        fund_id = CAPITAL_ACTIVE_ETFS[etf_code]
        print(f"\n[{i+1}/{len(targets)}] {etf_code} (fundId={fund_id})")

        holdings, tran_date = fetch_holdings(etf_code, fund_id)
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
    print(f"\n群益投信主動 ETF 更新完成 — 已更新: {success}，無變化: {unchanged}，失敗: {len(failed)}/{len(targets)}")
    if failed:
        print(f"失敗: {', '.join(failed)}")
        sys.exit(1)


if __name__ == "__main__":
    main()
