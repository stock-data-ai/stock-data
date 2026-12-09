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
#: 每股盈餘：單位 USD/shares。第 4 季跟營收一樣用「全年－前三季累計」推（同一份報告、同一科目），
#: 這是業界通用算法；股數每季不同，單季可能跟公司自己公布的差幾分，但四季加總等於全年（河流圖用近四季）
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


def _http_get(url: str):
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
        data = _http_get(TICKERS_URL) or {}
        _cik_map = {v["ticker"].upper(): int(v["cik_str"]) for v in data.values()}
    return _cik_map.get(code) or _cik_map.get(code.replace("-", "."))


def fetch_facts(cik: int):
    return _http_get(FACTS_URL.format(cik=cik))


def _d(s: str) -> date:
    return date.fromisoformat(s)


def _days(start: str, end: str) -> int:
    return (_d(end) - _d(start)).days


def _concept_versions(gaap: dict, name: str, unit: str, instant: bool) -> dict:
    """一個科目 → {(start, end): [(申報日, 值), …]}（舊→新）。

    數字沒變的重報（隔年季報裡的去年同期比較數）不算新版本：口徑從第一次申報那天就是這樣。
    """
    found = {}
    for r in (gaap.get(name) or {}).get("units", {}).get(unit, []):
        if r.get("form") not in PERIODIC_FORMS or instant != (r.get("start") is None):
            continue
        found.setdefault((r.get("start"), r["end"]), {})[r.get("filed", "")] = r["val"]
    out = {}
    for k, v in found.items():
        collapsed = []
        for filed, val in sorted(v.items()):
            if not collapsed or collapsed[-1][1] != val:
                collapsed.append((filed, val))
        out[k] = collapsed
    return out


def _series(gaap: dict, names, unit: str, instant: bool) -> list:
    """候選科目各自的版本表，依優先順序排。**各科目分開放**：相減的兩個數字必須同一個科目
    （NTAP 全年在 Revenues、9 個月累計只在 RevenueFromContract…，跨科目相減第 4 季會算錯）。"""
    return [v for v in (_concept_versions(gaap, n, unit, instant) for n in names) if v]


def _get(series: list, key):
    """某一期的版本：排名最前面、有這一期的科目。"""
    return next((c[key] for c in series if key in c), None)


def _keys(series: list) -> set:
    return {k for c in series for k in c}


def _as_of(versions, filed: str):
    """某一份報告申報當時的值：申報日 ≤ filed 的最新一版；沒有回 None。"""
    val = None
    for f, v in versions or []:
        if f <= filed:
            val = v
    return val


def _cumulative_pair(series: list, end: str):
    """累計到 end 的期間與「少一季」的累計期間，**同一個科目**：(長的版本, 短的版本)；找不到回 None。"""
    for concept in series:
        for (s, e) in concept:
            if e != end or s is None or _days(s, end) <= 100:
                continue
            for (s2, e2) in concept:
                if s2 == s and e2 is not None and 80 <= _days(e2, end) <= 100 and _days(s2, e2) >= 80:
                    return concept[(s, e)], concept[(s2, e2)]
    return None


def _anchor_filing(revenue: list, start: str, end: str):
    """這一季以哪一份報告為準（申報日）。整季所有欄位都用這份報告當時的數字，不各挑各的。

    - 營收直接申報了這 3 個月：就是那份報告
    - 第 4 季（公司不單獨申報）：全年－前三季累計，兩個數字要是**同一個申報週期**——
      全年取某一版年報，前三季累計取它之前 `SAME_CYCLE_DAYS` 天內申報的那一版。從最新的年報找起：
      重編過的配重編過的（EXC 2021），前三季從沒重編就配當年原始年報（JCI 2023：2024 年報重編成
      223.3 億、前三季 198.9 億沒重編，配錯會算成 24.4 億）。配不出來（JCI 2017）回 None，那季留空。
    """
    direct = _get(revenue, (start, end))
    if direct:
        return direct[-1][0]
    pair = _cumulative_pair(revenue, end)
    if not pair:
        return None
    long_versions, short_versions = pair
    for long_filed, _ in reversed(long_versions):
        if any(f and 0 <= _days(f, long_filed) <= SAME_CYCLE_DAYS for f, _ in short_versions):
            return long_filed
    return None


def _quarter_value(series: list, start: str, end: str, filed: str):
    """一季的值，取 `filed` 那份報告當時的數字：直接申報的 3 個月；沒有就同一科目的累計相減
    （第 4 季＝全年－前三季累計；現金流量表只給年初至今）。有一邊那時還沒申報就回 None。"""
    direct = _get(series, (start, end))
    if direct:
        return _as_of(direct, filed)
    pair = _cumulative_pair(series, end)
    if not pair:
        return None
    long_val, short_val = _as_of(pair[0], filed), _as_of(pair[1], filed)
    return long_val - short_val if long_val is not None and short_val is not None else None


def _latest(series: list) -> dict:
    """{期間: 最新申報的值}，同一期取排名最前面的科目。"""
    return {k: _get(series, k)[-1][1] for k in _keys(series)}


def periods_from_facts(facts: dict, today: date):
    """companyfacts → ([年度], [單季])，每筆 {start, end, 欄位: 值}。

    不是 10-K／10-Q 申報者、或營收不是美元、或最近一年沒有定期報告 → 回 None（照舊用 Yahoo）。
    """
    gaap = (facts or {}).get("facts", {}).get("us-gaap") or {}
    # 申報的數字照登，不依數字大小增刪（2026-12-09 使用者定的原則）；看起來怪的由 financial_checks 列清單
    revenue = _series(gaap, FLOW_CONCEPTS["revenue"], "USD", instant=False)
    if not revenue:
        return None
    revenue_keys = _keys(revenue)
    latest_end = max(e for _, e in revenue_keys)
    if (today - _d(latest_end)).days > 400:
        return None
    flows = {k: (revenue if k == "revenue" else _series(gaap, names, "USD", instant=False))
             for k, names in FLOW_CONCEPTS.items()}
    eps = _series(gaap, EPS_CONCEPTS, "USD/shares", instant=False)
    instants = {k: {e: v for (_, e), v in _latest(_series(gaap, names, "USD", instant=True)).items()}
                for k, names in INSTANT_CONCEPTS.items()}
    cutoff = date(today.year - KEEP_YEARS, today.month, 1)

    def build(start, end, quarter: bool):
        row = {"start": start, "end": end}
        filed = _anchor_filing(revenue, start, end) if quarter else None
        if quarter and filed is None:
            return row  # 配不出同一個申報週期：整季留空
        for k, series in flows.items():
            if quarter:
                v = _quarter_value(series, start, end, filed)
            else:
                versions = _get(series, (start, end))
                v = versions[-1][1] if versions else None
            if v is not None:
                row[k] = v
        if quarter:
            v = _quarter_value(eps, start, end, filed)
        else:
            versions = _get(eps, (start, end))
            v = versions[-1][1] if versions else None
        if v is not None:
            row["eps"] = v
        for k, series in instants.items():
            if end in series:
                row[k] = series[end]
        return row

    # 期別骨架用營收。年度＝約一年的期間。單季＝直接申報的 3 個月，或從累計期間推出的最後一季
    # （第 4 季沒有單獨申報：全年－9 個月累計；起點＝上一段累計的期末隔天）。同一個期末只留一筆。
    annual_keys, quarter_keys = {}, {}
    for (s, e) in revenue_keys:
        if _d(e) < cutoff:
            continue
        n = _days(s, e)
        if 350 <= n <= 380:
            annual_keys[e] = s
        elif 80 <= n <= 100:
            quarter_keys[e] = s
    for (s, e) in revenue_keys:
        if _d(e) < cutoff or e in quarter_keys or _days(s, e) <= 100:
            continue
        for (s2, e2) in revenue_keys:
            if s2 == s and 80 <= _days(e2, e) <= 100:
                quarter_keys[e] = (_d(e2).fromordinal(_d(e2).toordinal() + 1)).isoformat()
                break
    annual = [build(s, e, quarter=False) for e, s in sorted(annual_keys.items(), reverse=True)]
    quarterly = [row for e, s in sorted(quarter_keys.items(), reverse=True)
                 if (row := build(s, e, quarter=True)).get("revenue") is not None]
    return annual, quarterly
