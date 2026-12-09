"""
SEC EDGAR XBRL（companyfacts）→ 美股季報、年報的原始數字。

只負責「從申報檔取出每一期的數字」；期別標示（會計年度）、匯率、合併、比率由
`fetch_us_financials.py` 負責，兩個來源走同一套，不另寫一份。

為什麼加 SEC（2026-12-09 評估，樣本 48 家）：
- Yahoo 每次只給最近 5 季，SEC 中位數 59 季——成長品質「跟去年同期比」馬上算得出來
- 同一季營收 35/41 家一致；不一致的主要是 Yahoo 的錯（HLT 只給管理費當營收）
- 只有交 10-K／10-Q 的美國申報公司有季報；20-F／40-F 的外國公司（ASML、ARM 的 6-K 不在 XBRL）
  與 OTC ADR（BESIY、SIEGY）沒有，照舊用 Yahoo

SEC 規定 User-Agent 要有聯絡信箱，每秒最多 10 次請求。
"""

import gzip
import json
import time
import urllib.error
import urllib.request
from datetime import date

#: SEC 規定帶聯絡資訊；信箱與 stock_map `scripts/us-earnings/*.mjs` 的 SEC_USER_AGENT 同一個（使用者指定）
SEC_USER_AGENT = "stock-data financials rickytv0128@gmail.com"
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
#: 每秒最多 10 次；留餘裕
MIN_INTERVAL_S = 0.15
#: 只取定期報告（年報、季報與其更正），8-K 新聞稿的數字不算
PERIODIC_FORMS = {"10-K", "10-Q", "10-K/A", "10-Q/A", "10-KT", "10-KT/A"}
#: 保留幾年（季報、年報都是）；更早的不寫，檔案大小與前端圖表都夠用
KEEP_YEARS = 10
#: 累計相減時，長期間（例：全年）要在短期間（例：前三季）之後幾天內申報，才算同一個申報週期。
#: 年報通常在第三季季報後 3～5 個月申報；隔年以後的版本可能已重編，不能配
SAME_CYCLE_DAYS = 200
#: 單季營收要落在「該會計年度平均一季」的這個範圍內，否則是申報標錯（PLXS 單季標成幾萬元、第 4 季因此＝全年）。
#: 真實的大起大落都在範圍內：MU 營收翻倍約 1.4 倍、SEDG 崩跌約 0.4 倍
QUARTER_VS_YEAR_RANGE = (0.01, 3.0)

#: 欄位 → 候選科目，**依優先順序**。同一期有多個科目時取排前面的。
#: RevenueFromContractWithCustomer… 常常只是一部分：AMT 只有非租賃收入（總營收是 Revenues），
#: 金融業只有手續費（AXP 112 億，扣利息費用後的總營收 RevenuesNetOfInterestExpense 是 200 億）。
FLOW_CONCEPTS = {
    "revenue": ["Revenues", "RevenuesNetOfInterestExpense", "RevenueFromContractWithCustomerExcludingAssessedTax",
                "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet"],
    #: 只認公司自己申報的毛利，不用「營收－成本科目」自己算：服務業的成本科目常只是一部分（THC 會算出 94%）
    "grossProfit": ["GrossProfit"],
    "operatingIncome": ["OperatingIncomeLoss"],
    "netIncome": ["NetIncomeLoss", "ProfitLoss"],
    "preTaxIncome": ["IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
                     "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments"],
    "incomeTax": ["IncomeTaxExpenseBenefit"],
    "researchAndDevelopment": ["ResearchAndDevelopmentExpense",
                               "ResearchAndDevelopmentExpenseExcludingAcquiredInProcessCost"],
    "ocf": ["NetCashProvidedByUsedInOperatingActivities",
            "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"],
    "capex": ["PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets"],
}
#: 每股盈餘：單位 USD/shares，只取直接申報的單季與年度（不能相減推 Q4，股數每季不同）
EPS_CONCEPTS = ["EarningsPerShareDiluted", "EarningsPerShareBasicAndDiluted", "EarningsPerShareBasic"]
INSTANT_CONCEPTS = {
    "inventory": ["InventoryNet"],
    "accountsReceivable": ["AccountsReceivableNetCurrent"],
    "cashAndEquivalents": ["CashAndCashEquivalentsAtCarryingValue",
                           "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"],
    "assetsCurrent": ["AssetsCurrent"],
    "liabilitiesCurrent": ["LiabilitiesCurrent"],
    "assets": ["Assets"],
    "liabilities": ["Liabilities"],
}

_last_request = 0.0


def _get(url: str):
    """帶 UA、gzip、節流；404 回 None，429／5xx 重試兩次。"""
    global _last_request
    for attempt in range(3):
        wait = MIN_INTERVAL_S - (time.monotonic() - _last_request)
        if wait > 0:
            time.sleep(wait)
        _last_request = time.monotonic()
        req = urllib.request.Request(url, headers={"User-Agent": SEC_USER_AGENT, "Accept-Encoding": "gzip"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                body = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                return json.loads(body)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(2 * (attempt + 1))
                continue
            raise
    return None


_cik_map = None


def cik_of(code: str):
    """stock_map 美股代號 → CIK；SEC 沒有（OTC ADR、外國公司）回 None。BRK-B 在 SEC 是 BRK-B。"""
    global _cik_map
    if _cik_map is None:
        data = _get(TICKERS_URL) or {}
        _cik_map = {v["ticker"].upper(): int(v["cik_str"]) for v in data.values()}
    return _cik_map.get(code) or _cik_map.get(code.replace("-", "."))


def fetch_facts(cik: int):
    return _get(FACTS_URL.format(cik=cik))


def _d(s: str) -> date:
    return date.fromisoformat(s)


def _days(start: str, end: str) -> int:
    return (_d(end) - _d(start)).days


def _versions(gaap: dict, names, unit: str, instant: bool):
    """候選科目 → {(start, end): [(申報日, 值), …]}（舊→新）。

    同一期只留排名最前面那個科目的各次申報；同一天申報多次取最後一筆。
    保留各版本是為了相減時對齊口徑（見 `_quarter_value`）。
    """
    found = {}
    for rank, name in enumerate(names):
        for r in (gaap.get(name) or {}).get("units", {}).get(unit, []):
            if r.get("form") not in PERIODIC_FORMS:
                continue
            if instant != (r.get("start") is None):
                continue
            key = (r.get("start"), r["end"])
            best_rank = found.get(key, (rank, None))[0]
            if rank > best_rank:
                continue
            if rank < best_rank or key not in found:
                found[key] = (rank, {})
            found[key][1][r.get("filed", "")] = r["val"]
    out = {}
    for k, (_, v) in found.items():
        # 數字沒變的重報（隔年季報裡的去年同期比較數）不算新版本：口徑從第一次申報那天就是這樣
        collapsed = []
        for filed, val in sorted(v.items()):
            if not collapsed or collapsed[-1][1] != val:
                collapsed.append((filed, val))
        out[k] = collapsed
    return out


def _latest(series: dict) -> dict:
    """{期間: 最新申報的值}（含更正）。"""
    return {k: v[-1][1] for k, v in series.items()}


def _quarter_value(series: dict, start: str, end: str):
    """一季（start～end）的值：直接申報的 3 個月；沒有就用同一個起點的累計數相減
    （公司不單獨申報第 4 季，現金流量表只給年初至今：第 4 季＝全年－前三季累計）。

    相減的兩個數字要是**同一個申報週期**的：公司出售事業、分拆後會重編全年數字，
    前三季累計卻常常沒有重編，拿最新的相減就錯（EXC 2020 第 4 季營收算成 -82.6 億；
    JCI 2023 年報 2024 年重編成 223.3 億，前三季累計 198.9 億從沒重編，相減只剩 24.4 億）。
    所以配對「前三季累計的某一版」與「它之後 `SAME_CYCLE_DAYS` 天內申報的全年」（＝同一輪的年報），
    **從最新的版本找起**——重編過的前三季配重編過的全年（EXC 2021，跟重編後的第 1～3 季同口徑）；
    前三季沒重編過（數字沒變的重報不算新版，見 `_versions`）就配當年的原始年報（JCI 2023）。
    配不出來（JCI 2017 只剩重編後的全年）就回 None：寧可空著，不放錯的數字。
    """
    if (start, end) in series:
        return series[(start, end)][-1][1]
    for (s, e), long_versions in series.items():  # 找同一個年初、累計到 end 的期間
        if e != end or s is None or _days(s, end) <= 100:
            continue
        for (s2, e2), short_versions in series.items():
            if not (s2 == s and e2 is not None and 80 <= _days(e2, end) <= 100 and _days(s2, e2) >= 80):
                continue
            for short_filed, short_val in reversed(short_versions):
                long_val = next((v for f, v in long_versions
                                 if f and short_filed and 0 <= _days(short_filed, f) <= SAME_CYCLE_DAYS), None)
                if long_val is not None:
                    return long_val - short_val
            return None
    return None


def periods_from_facts(facts: dict, today: date):
    """companyfacts → ([年度], [單季])，每筆 {start, end, 欄位: 值}。

    不是 10-K／10-Q 申報者、或營收不是美元、或最近一年沒有定期報告 → 回 None（照舊用 Yahoo）。
    """
    gaap = (facts or {}).get("facts", {}).get("us-gaap") or {}
    # 營收是 0 的申報當作沒有：PLXS 單季與 9 個月累計都標 0（標錯科目），全年－0 會把整年算成第 4 季。
    # 真的沒營收的公司（生技）於是沒有 SEC 季報，照舊用 Yahoo
    revenue = {k: v for k, v in _versions(gaap, FLOW_CONCEPTS["revenue"], "USD", instant=False).items()
               if v[-1][1] != 0}
    if not revenue:
        return None
    latest_end = max(e for _, e in revenue)
    if (today - _d(latest_end)).days > 400:
        return None
    flows = {k: (revenue if k == "revenue" else _versions(gaap, names, "USD", instant=False))
             for k, names in FLOW_CONCEPTS.items()}
    eps = _latest(_versions(gaap, EPS_CONCEPTS, "USD/shares", instant=False))
    instants = {k: {e: v for (_, e), v in _latest(_versions(gaap, names, "USD", instant=True)).items()}
                for k, names in INSTANT_CONCEPTS.items()}
    cutoff = date(today.year - KEEP_YEARS, today.month, 1)

    def build(start, end, quarter: bool):
        row = {"start": start, "end": end}
        for k, series in flows.items():
            if quarter:
                v = _quarter_value(series, start, end)
            else:
                v = series[(start, end)][-1][1] if (start, end) in series else None
            if v is not None:
                row[k] = v
        if (start, end) in eps:
            row["eps"] = eps[(start, end)]
        for k, series in instants.items():
            if end in series:
                row[k] = series[end]
        return row

    # 期別骨架用營收。年度＝約一年的期間。單季＝直接申報的 3 個月，或從累計期間推出的最後一季
    # （第 4 季沒有單獨申報：全年－9 個月累計；起點＝上一段累計的期末隔天）。同一個期末只留一筆。
    annual_keys, quarter_keys = {}, {}
    for (s, e) in revenue:
        if _d(e) < cutoff:
            continue
        n = _days(s, e)
        if 350 <= n <= 380:
            annual_keys[e] = s
        elif 80 <= n <= 100:
            quarter_keys[e] = s
    for (s, e) in revenue:
        if _d(e) < cutoff or e in quarter_keys or _days(s, e) <= 100:
            continue
        for (s2, e2) in revenue:
            if s2 == s and 80 <= _days(e2, e) <= 100:
                quarter_keys[e] = (_d(e2).fromordinal(_d(e2).toordinal() + 1)).isoformat()
                break
    annual = [build(s, e, quarter=False) for e, s in sorted(annual_keys.items(), reverse=True)]
    # 推算出負營收＝口徑仍對不起來，那季不收（寧可空著，不放錯的數字）；營收 0 是真的（生技、空殼）照收
    quarterly = [row for e, s in sorted(quarter_keys.items(), reverse=True)
                 if (row := build(s, e, quarter=True)).get("revenue") is not None and row["revenue"] >= 0
                 and _plausible_quarter(row, annual)]
    return annual, quarterly


def _plausible_quarter(q: dict, annual: list) -> bool:
    """單季營收跟所屬會計年度比，離譜（標錯單位、標錯科目）就不收；找不到年度的照收。"""
    year = next((a for a in annual if a["start"] <= q["end"] <= a["end"] and a.get("revenue")), None)
    if not year or year["revenue"] <= 0:
        return True
    lo, hi = QUARTER_VS_YEAR_RANGE
    return lo <= q["revenue"] / (year["revenue"] / 4) <= hi
