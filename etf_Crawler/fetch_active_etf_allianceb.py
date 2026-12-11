#!/usr/bin/env python3
"""
聯博投信主動型 ETF 持股爬蟲

支援 ETF：
  00404A  主動聯博動能50 (shareClassId: TW00000404A5)
  被動式 見 PASSIVE_ETFS；入口 fetch_passive()（run_passive_etf.py 呼叫，債券＋股票＋期貨）

資料來源：GET https://webapi.alliancebernstein.com/v2/funds/tw/zh-tw/investor/{shareClassId}/holdings
  公開 JSON，不需 token／cookie。可帶 ?date=YYYY-MM-DD（持股日），不帶取最新。
  官網申購買回清單頁（abfunds.com.tw/zh-tw/etfs/pcf.TW00000404A5.html）是 React 殼，資料來自這支。
  休市日或未來日期回 200、domesticHoldings 為 null。

日期：domesticHoldings[].asOfDate（MM/DD/YYYY）就是持股日。另一支 /basket 的 date 參數是
清單公告日，不要拿來當持股日。2026-10-01 對過：?date=2026-09-29 與 CMoney 09-29 存檔
52 檔股數完全相同、期貨列一致。

輸出對齊 CMoney 舊檔：股票＋期貨（期貨無代號），選擇權不收（CMoney 也沒有）。
名稱沿用官網全名（「台灣積體電路製造」），CMoney 存的也是這個。

用法：
  uv run etf_Crawler/fetch_active_etf_allianceb.py           # 全部
  uv run etf_Crawler/fetch_active_etf_allianceb.py 00404A    # 指定
"""

import re
import sys
import time
from pathlib import Path
from typing import Optional

from etf_utils import create_session, write_github_output, write_holdings_update, classify_holding_code
from etf_utils import clean_holding_name, futures_holding, parse_number

REPO_ROOT = Path(__file__).parent.parent
ETF_DATA_DIR = REPO_ROOT / "src/data/etf"

API_URL = "https://webapi.alliancebernstein.com/v2/funds/tw/zh-tw/investor/{share_class}/holdings"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}

AB_ACTIVE_ETFS = {
    "00404A": "TW00000404A5",  # 主動聯博動能50
}

KEEP_CATEGORIES = ("holdings-section-equity", "holdings-section-futures")

session = create_session()


def fetch_holdings(etf_code: str) -> tuple:
    """回傳 (holdings, tran_date_str)。"""
    url = API_URL.format(share_class=AB_ACTIVE_ETFS[etf_code])
    print(f"  抓取 {etf_code} ({AB_ACTIVE_ETFS[etf_code]})", end=" ... ", flush=True)

    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            resp = session.get(url, headers=HEADERS, timeout=45)
            resp.raise_for_status()
            sections = resp.json().get("domesticHoldings") or []

            tran_date = None
            holdings = []
            for sec in sections:
                if not tran_date and sec.get("asOfDate"):
                    mm, dd, yyyy = sec["asOfDate"].split("/")
                    tran_date = f"{yyyy}-{mm}-{dd}"
                if sec.get("holdingCategory") not in KEEP_CATEGORIES:
                    continue
                for h in sec.get("holdings") or []:
                    try:
                        weight = round(float(h.get("holdingPerc") or 0), 2)
                        shares = int(float(h.get("holdingShares") or 0))
                    except (TypeError, ValueError):
                        continue
                    if weight <= 0 and shares <= 0:
                        continue
                    entry = {"name": (h.get("holding") or "").strip(), "weight": weight,
                             "shares": shares if shares > 0 else None}
                    code = (h.get("holdingCode") or "").strip()
                    tw_code, _ = classify_holding_code(code, entry["name"])  # 只收台股
                    if tw_code:
                        entry["code"] = tw_code
                    holdings.append(entry)
            holdings.sort(key=lambda x: -x["weight"])   # API 回傳沒有排序

            if not holdings:
                print(f"無持股資料（第 {attempt}/{max_attempts} 次）")
                if attempt < max_attempts:
                    time.sleep(attempt * 10)
                    continue
                return [], tran_date

            print(f"{len(holdings)} 筆，日期 {tran_date}")
            return holdings, tran_date

        except Exception as e:
            print(f"失敗: {e}（第 {attempt}/{max_attempts} 次）")
            if attempt < max_attempts:
                time.sleep(attempt * 10)

    return [], None


# ─── 被動式 ────────────────────────────────────────────────────────────────────
# 被動式 ETF（run_passive_etf.py 使用）：代號 → shareClassId
# （取自 https://webapi.alliancebernstein.com/v2/funds/tw/zh-tw/investor/etf，官網 ETF 專區用的清單）
PASSIVE_ETFS = {
    "00984D": "TW00000984D0",  # 聯博全球非投等債（債券＋美國公債期貨）
}
# 持股標海外收盤日的被動式（比台股晚一個交易日）：run_passive_etf.py 據此把應有日期往前一天。
# asOfDate 本身就是持股日（與 CMoney 舊資料同一套標法），不換算。
PASSIVE_LAGGED = {"00984D"}

# 期貨列沒有代號，只有名稱（US 10YR NOTE (CBT)MAR27 19-MAR-2027）：名稱 → CBOT 商品代碼，
# 契約年月取名稱裡的 MAR27。遇到沒列的名稱 futures_holding 會告警並略過，看到再補。
# CMoney 舊資料的代碼是它自己的流水號（202703F0004），對不上，換來源那天期貨列會顯示成換新。
FUTURES_PRODUCT = {
    "US 2YR NOTE": "ZT",
    "US 5YR NOTE": "ZF",
    "US 10YR NOTE": "ZN",
    "US 10YR ULTRA": "TN",
    "US LONG BOND": "ZB",
    "US ULTRA BOND": "UB",
}
_FUTURES_MONTH_RE = re.compile(r"\b(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)(\d{2})\b")
_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")


def _futures_code(name: str) -> str:
    """US 10YR NOTE (CBT)MAR27 19-MAR-2027 → 202703ZN；看不懂回空字串（futures_holding 會告警）。"""
    m = _FUTURES_MONTH_RE.search(name.upper())
    product = next((v for k, v in FUTURES_PRODUCT.items() if name.upper().startswith(k)), "")
    if not m or not product:
        return ""
    return f"20{m[2]}{_MONTHS.index(m[1]) + 1:02d}{product}"


def fetch_passive(etf_code: str) -> tuple:
    """被動式：回傳 (holdings, 持股日 YYYY-MM-DD)；抓不到回 ([], None)。

    同一支 holdings API（一次請求、不重試）：holdings-section-bond（holdingCode＝ISIN 放 foreignCode、
    holdingShares＝面額，API 給 3968999.9 這類浮點要 round）、holdings-section-equity、
    holdings-section-futures（見 FUTURES_PRODUCT）。現金、保證金在 otherAsset，不收。
    """
    share_class = PASSIVE_ETFS.get(etf_code)
    if not share_class:
        print(f"  [ERROR] 不支援的被動式 ETF：{etf_code}")
        return [], None
    try:
        resp = session.get(API_URL.format(share_class=share_class), headers=HEADERS, timeout=45)
        resp.raise_for_status()
        sections = resp.json().get("domesticHoldings") or []
    except Exception as e:
        print(f"  [ERROR] {etf_code} 抓取失敗：{e}")
        return [], None

    holdings, holdings_date = [], None
    for sec in sections:
        if not holdings_date and sec.get("asOfDate"):
            mm, dd, yyyy = sec["asOfDate"].split("/")
            holdings_date = f"{yyyy}-{mm}-{dd}"
        category = sec.get("holdingCategory")
        for h in sec.get("holdings") or []:
            name = clean_holding_name(h.get("holding"))
            weight, shares = parse_number(h.get("holdingPerc")), parse_number(h.get("holdingShares"))
            if category == "holdings-section-futures":
                f = futures_holding(etf_code, name, weight, shares, _futures_code(name))
                if f:
                    holdings.append(f)
                continue
            if category not in ("holdings-section-bond", "holdings-section-equity"):
                continue
            if weight is None or round(weight, 2) <= 0:
                continue
            entry = {"name": name, "weight": round(weight, 2),
                     "shares": int(round(shares)) if shares is not None else None}
            tw_code, foreign_code = classify_holding_code(h.get("holdingCode"), name)
            if tw_code:
                entry["code"] = tw_code
            elif foreign_code:
                entry["foreignCode"] = foreign_code
            holdings.append(entry)
    if not holdings:
        return [], None
    holdings.sort(key=lambda x: -x["weight"])
    return holdings, holdings_date


def update_etf_json(etf_code: str, holdings: list, tran_date: Optional[str]) -> bool:
    return write_holdings_update(ETF_DATA_DIR / f"{etf_code}.json", etf_code, holdings, tran_date)


def main():
    targets = sys.argv[1:] if len(sys.argv) > 1 else list(AB_ACTIVE_ETFS.keys())

    success, failed, unchanged = 0, [], 0
    results: dict = {}

    for i, etf_code in enumerate(targets):
        if etf_code not in AB_ACTIVE_ETFS:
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
    print(f"\n聯博投信主動 ETF 更新完成 — 已更新: {success}，無變化: {unchanged}，失敗: {len(failed)}/{len(targets)}")
    if failed:
        print(f"失敗: {', '.join(failed)}")
        sys.exit(1)


if __name__ == "__main__":
    main()
