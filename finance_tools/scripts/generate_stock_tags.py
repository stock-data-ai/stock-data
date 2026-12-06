#!/usr/bin/env python3
"""個股標籤 → src/data/market/stock-tags.json（GitHub Pages 公開；stock_map 前端 useStockTagsMap 讀）。

    python finance_tools/scripts/generate_stock_tags.py                # 全部公司：期貨＋財務標籤
    python finance_tools/scripts/generate_stock_tags.py --futures-only # 只更新期貨標籤
    python finance_tools/scripts/generate_stock_tags.py --codes 2330 2454

2026-12 從 stock_map scripts/maintenance/generate_stock_tags.py 搬來（以前本 repo 的排程要 clone 私有的
stock_map、在那邊跑、再推回去）。計算規則照搬，標籤 ID 與 stock_map `src/features/company/lib/stockTags.ts` 對應；
EPS 成長的判準與 stock_map `financialUtils.ts` 的 `lastTwoCompleteYears` 相同（stock_map
test_methods/financial-pipeline/consumer.test.mjs 跨語言比對這支）。

輸入：
- 名單：`src/data/layer3/companies/companies-all.json`（CI 由 .github/actions/fetch-roster 從 stock_map 取來）。
- 財報：本 repo 的 company-financials(-us)。
- 期貨標的：期交所 OpenAPI SSFLists。
- 董監質押警示門檻：stock_map `src/shared/constants/board-pledge.json`（網站多處共用，只有那一份）。

只用 Python 標準函式庫（不 import finance_tools，CI 不必 uv sync）。
"""

import argparse
import csv
import functools
import io
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
OUTPUT_FILE = REPO_ROOT / "src" / "data" / "market" / "stock-tags.json"
COMPANIES_ALL = REPO_ROOT / "src" / "data" / "layer3" / "companies" / "companies-all.json"
# 期交所 OpenAPI（政府資料開放授權）。2026-11-04 以前抓網站的 stockMargining 網頁，
# 期交所網站條款要求轉載先取得同意，改走 OpenAPI；當天比對 4 碼代號 254 檔與網頁版完全相同。
TAIFEX_URL = "https://openapi.taifex.com.tw/v1/SSFLists"

# 允許一段連字號：BRK-B。只認純字母時它會被當台股、去抓台股財報檔（404），標籤永遠算不出來。
# 與 finance_tools/us_financials/fetch_us_financials.US_CODE_RE 同一條規則。
US_CODE_RE = re.compile(r'^[A-Za-z]+(?:-[A-Za-z]+)?$')

# 上游（期貨清單／財務資料）抓失敗時，標籤會被大量剝除然後靜默覆寫，燈還是綠的。
# 寫檔一律走 _write_result()，掉超過這個比例就中止。
MAX_TAG_DROP = 0.30


def _write_result(result: dict, prev_count: int) -> None:
    n = len(result)
    if prev_count and n < prev_count * (1 - MAX_TAG_DROP):
        drop = (1 - n / prev_count) * 100
        print(f"[ABORT] 含標籤公司數從 {prev_count} 掉到 {n}"
              f"（-{drop:.0f}%，超過 {MAX_TAG_DROP:.0%} 門檻），疑似上游抓取失敗，未寫檔。")
        sys.exit(1)
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)


# ── Tag IDs (mirrors stockTags.ts) ───────────────────────────────────────────

TAG_REVENUE_NEW_HIGH = "revenue_new_high"
TAG_REVENUE_YOY_GROWTH = "revenue_yoy_growth"
TAG_REVENUE_CONSECUTIVE_GROWTH = "revenue_consecutive_growth"
TAG_FOREIGN_NET_BUY = "foreign_net_buy"
TAG_TRUST_NET_BUY = "trust_net_buy"
TAG_EPS_GROWTH = "eps_growth"
TAG_HAS_FUTURES = "has_futures"
TAG_BOARD_PLEDGE_HIGH = "board_pledge_high"

# 董監質押警示門檻（%，≥ 即標）。與網站同一份設定檔：src/shared/constants/board-pledge.json
# （公司頁、內部人卡片、持股健檢都讀它）。以前這裡沒有這個標籤、網站有三份門檻（≥ 與 > 混用）。
# CI 由 update-stock-tags.yml 從 stock_map 取來放在 BOARD_PLEDGE_FILE；本機讀並列的 ../stock_map。
# 第一次算到才讀（測試只測其他規則時不需要這個檔）。
@functools.cache
def board_pledge_alert_pct() -> float:
    path = os.environ.get("BOARD_PLEDGE_FILE") or str(
        REPO_ROOT.parent / "stock_map" / "src" / "shared" / "constants" / "board-pledge.json")
    with open(path, encoding="utf-8") as f:
        return json.load(f)["alertPct"]

# Tags managed by automation (not safe to preserve across full rebuilds)
COMPUTED_TAGS = {
    TAG_REVENUE_NEW_HIGH,
    TAG_REVENUE_YOY_GROWTH,
    TAG_REVENUE_CONSECUTIVE_GROWTH,
    TAG_FOREIGN_NET_BUY,
    TAG_TRUST_NET_BUY,
    TAG_EPS_GROWTH,
    TAG_HAS_FUTURES,
    TAG_BOARD_PLEDGE_HIGH,
}

# ── TAIFEX OpenAPI ────────────────────────────────────────────────────────────

def parse_futures_codes(raw: bytes) -> set[str]:
    """SSFLists 回應 → 有股票期貨的 4 碼代號。

    端點 2026-12 實測回 CSV（`Accept: application/json` 也一樣），代號在「證券代號」欄；
    以前是 JSON 的 `StockCode`——那時寫的 json.load 從此每次都失敗，期貨標籤停在 10 月底沒人發現。兩種都收。
    只取 4 碼代號，與舊網頁版的解析規則相同：0050／0052／0056 會留下，6 碼 ETF（00878…）不列入。
    """
    text = raw.decode("utf-8-sig").strip()
    if text.startswith("["):
        values = [str(r.get("StockCode") or "") for r in json.loads(text)]
    else:
        values = [r.get("證券代號") or "" for r in csv.DictReader(io.StringIO(text))]
    return {c for v in values if re.fullmatch(r"\d{4}", c := v.strip())}


def fetch_futures_codes() -> set[str] | None:
    """Return the set of 4-digit stock codes that have single stock futures contracts.

    抓不到時回傳 None，由呼叫端決定沿用上一版。
    """
    print(f"Fetching TAIFEX futures list from {TAIFEX_URL} ...")
    req = urllib.request.Request(TAIFEX_URL, headers={"User-Agent": "Mozilla/5.0"})
    # 期交所偶爾逾時（2026-10-15）或回空白內容（2026-11-08 週日早上兩次），重試幾次再放棄
    for attempt in range(1, 5):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                codes = parse_futures_codes(resp.read())
            if codes:
                print(f"  → Found {len(codes)} stocks with futures contracts")
                return codes
            print(f"  第 {attempt} 次抓到 0 筆")
        except (urllib.error.URLError, TimeoutError, ValueError, UnicodeDecodeError) as e:
            print(f"  第 {attempt} 次抓取失敗（{e}）")
        if attempt < 4:
            time.sleep(20)
    return None


# ── Financial data helpers ────────────────────────────────────────────────────

def fetch_financials(code: str) -> dict | None:
    """本 repo 的財報檔（標籤接在資料更新之後跑，讀的就是剛寫好的那份）。沒有或壞掉回 None。"""
    sub = "company-financials-us" if US_CODE_RE.match(code) else "company-financials"
    path = REPO_ROOT / "src" / "data" / "layer3" / sub / f"{code}.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None


def last_two_complete_years(annual) -> tuple[dict, dict] | None:
    """最近兩個「完整、而且相鄰」的年度（今年, 前一年），湊不到就回 None。

    與 `src/features/company/lib/financialUtils.ts` 的 `lastTwoCompleteYears` **同一個判準**：
    這支產出的 `stock-tags.json` 給供應鏈列表與公司頁用，公司頁則在 App 端即時算，
    兩邊不一致時同一家公司會在兩個畫面上標籤不同。
    未滿四季的年度（生產端標 note "累季"）只累計到目前的季數，不能拿來跟整年比；
    中間缺一年也不比。
    """
    full = sorted(
        (a for a in (annual or [])
         if a.get("note") != "累季" and isinstance(a.get("eps"), (int, float))
         and math.isfinite(a["eps"])),
        key=lambda a: a["year"], reverse=True,
    )
    if len(full) < 2 or full[0]["year"] - full[1]["year"] != 1:
        return None
    return full[0], full[1]


def drop_delisted(result: dict, roster_codes: set) -> list[str]:
    """名單上已經沒有的代號，標籤整筆拿掉。回傳被拿掉的代號。

    這支每次只重算「這次處理的公司」，其餘沿用上一版——所以下市的公司永遠不會被重算到，
    標籤就一直留著（2026-09-11 實測 2867、6806 下市後仍掛著標籤）。
    與 stock-data `prune-financials` 同一個政策：名單沒有＝資料就沒有。
    """
    gone = sorted(c for c in result if c not in roster_codes)
    for code in gone:
        del result[code]
    return gone


def compute_us_financial_tags(data: dict) -> list[str]:
    tags: list[str] = []
    historical = data.get("historical", {})

    # Revenue YoY from most recent quarter vs same quarter last year
    quarterly = historical.get("quarterly") or []
    if len(quarterly) >= 5:
        sorted_q = sorted(quarterly, key=lambda q: (q["year"], q.get("quarter", 0)), reverse=True)
        latest = sorted_q[0]
        same_q_prev = next(
            (q for q in sorted_q[1:] if q.get("quarter") == latest.get("quarter")
             and q["year"] == latest["year"] - 1), None
        )
        if same_q_prev and latest.get("revenue") and same_q_prev.get("revenue"):
            yoy = (latest["revenue"] / same_q_prev["revenue"] - 1) * 100
            if yoy > 0:
                tags.append(TAG_REVENUE_YOY_GROWTH)

    # EPS growth (annual)
    pair = last_two_complete_years(historical.get("annual"))
    if pair and pair[0]["eps"] > pair[1]["eps"]:
        tags.append(TAG_EPS_GROWTH)

    return tags


def compute_financial_tags(data: dict) -> list[str]:
    tags: list[str] = []
    historical = data.get("historical", {})

    # ── Monthly revenue ──────────────────────────────────────────────────────
    monthly = historical.get("monthlyRevenue") or []
    if monthly:
        sorted_monthly = sorted(
            monthly, key=lambda m: (m["year"], m["month"]), reverse=True
        )
        latest = sorted_monthly[0]

        if latest.get("yoy") is not None and latest["yoy"] > 0:
            tags.append(TAG_REVENUE_YOY_GROWTH)

        recent3 = sorted_monthly[:3]
        if len(recent3) == 3 and all(
            m.get("yoy") is not None and m["yoy"] > 0 for m in recent3
        ):
            tags.append(TAG_REVENUE_CONSECUTIVE_GROWTH)

        recent12 = sorted_monthly[:12]
        if len(recent12) >= 3:
            max_rev = max(m["revenue"] for m in recent12)
            if latest["revenue"] >= max_rev:
                tags.append(TAG_REVENUE_NEW_HIGH)

    # ── Institutional investors ──────────────────────────────────────────────
    institutional = historical.get("institutionalInvestors") or {}
    if institutional:
        dates = sorted(institutional.keys(), reverse=True)[:5]
        if dates:
            foreign_net = sum(
                institutional[d].get("foreign_buy", 0) - institutional[d].get("foreign_sell", 0)
                for d in dates
            )
            if foreign_net > 0:
                tags.append(TAG_FOREIGN_NET_BUY)

            trust_net = sum(
                institutional[d].get("trust_buy", 0) - institutional[d].get("trust_sell", 0)
                for d in dates
            )
            if trust_net > 0:
                tags.append(TAG_TRUST_NET_BUY)

    # ── Annual EPS ───────────────────────────────────────────────────────────
    pair = last_two_complete_years(historical.get("annual"))
    if pair and pair[0]["eps"] > pair[1]["eps"]:
        tags.append(TAG_EPS_GROWTH)

    # ── 董監質押 ─────────────────────────────────────────────────────────────
    # pledgePct 為 None＝董監持股合計為 0（KY／控股架構），那是「算不出來」不是「沒質押」，不標。
    pledge = ((data.get("insiderHoldingsRecent") or {}).get("boardTotals") or {}).get("pledgePct")
    if pledge is not None and pledge >= board_pledge_alert_pct():
        tags.append(TAG_BOARD_PLEDGE_HIGH)

    return tags


# ── Main ─────────────────────────────────────────────────────────────────────

def load_roster() -> dict:
    """companies-all.json：{代號: {name, isETF, ...}}。"""
    with open(COMPANIES_ALL, encoding="utf-8") as f:
        return json.load(f)


def main():
    parser = argparse.ArgumentParser(description="Generate src/data/market/stock-tags.json")
    parser.add_argument("--codes", nargs="*", help="Specific company codes to update")
    parser.add_argument("--futures-only", action="store_true",
                        help="Only update has_futures tags (skip financial data)")
    args = parser.parse_args()

    if OUTPUT_FILE.exists():
        with open(OUTPUT_FILE, encoding="utf-8") as f:
            result: dict[str, list[str]] = json.load(f)
    else:
        result = {}
    prev_count = len(result)
    roster = load_roster()

    # 名單外的代號先清掉。只在「不是指定幾檔」時做——`--codes` 是局部修補，不代表全貌。
    # 名單明顯殘缺就不清，寧可多留幾筆舊標籤，也不要把一大片清空。
    if not args.codes and len(roster) >= 2000:
        gone = drop_delisted(result, set(roster))
        if gone:
            print(f"  移除 {len(gone)} 檔已不在名單的標籤：{', '.join(gone)}")

    # ── Step 1: has_futures ─────────────────────────────────────────────────
    futures_codes = fetch_futures_codes()
    if not futures_codes:
        # 0 筆或抓不到都視為來源失敗；照算會清光所有 has_futures 標籤
        if args.futures_only:
            print("[ABORT] 期貨標的清單抓不到或 0 筆，只更新期貨標籤的模式沒有其他事可做。")
            sys.exit(1)
        print("[WARN] 期貨標的清單抓不到或 0 筆，沿用上一版 has_futures，其他標籤照常更新。")
    else:
        for code in list(result.keys()):
            result[code] = [t for t in result[code] if t != TAG_HAS_FUTURES]
            if not result[code]:
                del result[code]
        for code in futures_codes:
            if code not in result:
                result[code] = []
            if TAG_HAS_FUTURES not in result[code]:
                result[code].append(TAG_HAS_FUTURES)
        print(f"  Updated has_futures for {len(futures_codes)} stocks")

    if args.futures_only:
        _write_result(result, prev_count)
        print(f"\nDone. Output: {OUTPUT_FILE}")
        return

    # ── Step 2: financial tags（非 ETF）──────────────────────────────────────
    companies = [{"code": c, "name": v.get("name")} for c, v in roster.items() if not v.get("isETF")]
    if args.codes:
        companies = [c for c in companies if c["code"] in args.codes]

    print(f"\nProcessing financial tags for {len(companies)} companies...")
    ok = skip = 0
    for i, company in enumerate(companies, 1):
        code = company["code"]
        data = fetch_financials(code)
        if data is None:
            skip += 1
            continue

        computed = compute_us_financial_tags(data) if US_CODE_RE.match(code) else compute_financial_tags(data)
        # Preserve non-computed tags (e.g., manually added ones not in COMPUTED_TAGS)
        existing = result.get(code, [])
        preserved = [t for t in existing if t not in COMPUTED_TAGS or t == TAG_HAS_FUTURES]
        merged = preserved + computed
        if merged:
            result[code] = merged
        else:
            result.pop(code, None)
        ok += 1

    _write_result(result, prev_count)
    print(f"\nDone: {ok} processed, {skip} skipped")
    print(f"Output: {OUTPUT_FILE}")
    print(f"Companies with tags: {len(result)}")


if __name__ == "__main__":
    main()
