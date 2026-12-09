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

#: 欄位 → 候選科目，**依優先順序**。同一期有多個科目時取排前面的（AMT 的
#: RevenueFromContractWithCustomer… 只是非租賃收入，總營收是 Revenues）。
FLOW_CONCEPTS = {
    "revenue": ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
                "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet",
                "RevenuesNetOfInterestExpense"],
    "costOfRevenue": ["CostOfRevenue", "CostOfGoodsAndServicesSold", "CostOfGoodsSold"],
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


def _pick(gaap: dict, names, unit: str, instant: bool):
    """候選科目 → {(start, end): val}。同一期取排名前面的科目，同科目取最晚申報（含更正）。"""
    best = {}
    for rank, name in enumerate(names):
        for r in (gaap.get(name) or {}).get("units", {}).get(unit, []):
            if r.get("form") not in PERIODIC_FORMS:
                continue
            if instant != (r.get("start") is None):
                continue
            key = (r.get("start"), r["end"])
            score = (-rank, r.get("filed", ""))
            if key not in best or score > best[key][0]:
                best[key] = (score, r["val"])
    return {k: v for k, (_, v) in best.items()}


def _quarter_value(series: dict, start: str, end: str):
    """一季（start～end）的值：直接申報的 3 個月；沒有就用同一個起點的累計數相減
    （現金流量表只給年初至今；第 4 季＝全年－前三季累計）。"""
    if (start, end) in series:
        return series[(start, end)]
    for (s, e), v in series.items():  # 找同一個年初、累計到 end 的期間
        if e != end or s is None or _days(s, end) <= 100:
            continue
        for (s2, e2), v2 in series.items():
            if s2 == s and e2 is not None and 80 <= _days(e2, end) <= 100 and _days(s2, e2) >= 80:
                return v - v2
    return None


def periods_from_facts(facts: dict, today: date):
    """companyfacts → ([年度], [單季])，每筆 {start, end, 欄位: 值}。

    不是 10-K／10-Q 申報者、或營收不是美元、或最近一年沒有定期報告 → 回 None（照舊用 Yahoo）。
    """
    gaap = (facts or {}).get("facts", {}).get("us-gaap") or {}
    revenue = _pick(gaap, FLOW_CONCEPTS["revenue"], "USD", instant=False)
    if not revenue:
        return None
    latest_end = max(e for _, e in revenue)
    if (today - _d(latest_end)).days > 400:
        return None
    flows = {k: (revenue if k == "revenue" else _pick(gaap, names, "USD", instant=False))
             for k, names in FLOW_CONCEPTS.items()}
    eps = _pick(gaap, EPS_CONCEPTS, "USD/shares", instant=False)
    instants = {k: {e: v for (_, e), v in _pick(gaap, names, "USD", instant=True).items()}
                for k, names in INSTANT_CONCEPTS.items()}
    cutoff = date(today.year - KEEP_YEARS, today.month, 1)

    def build(start, end, quarter: bool):
        row = {"start": start, "end": end}
        for k, series in flows.items():
            v = _quarter_value(series, start, end) if quarter else series.get((start, end))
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
    quarterly = [row for e, s in sorted(quarter_keys.items(), reverse=True)
                 if "revenue" in (row := build(s, e, quarter=True))]
    return annual, quarterly
