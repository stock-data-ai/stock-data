"""SEC companyfacts → 季報、年報（2026-12-09）。全離線，用手造的申報資料。"""

from datetime import date

from finance_tools.us_financials import fetch_us_financials as us
from finance_tools.us_financials import sec_facts as sec


def fact(start, end, val, form="10-Q", filed="2026-11-01"):
    r = {"end": end, "val": val, "form": form, "filed": filed}
    if start:
        r["start"] = start
    return r


def facts(**concepts):
    return {"facts": {"us-gaap": {name: {"units": {unit: rows}} for name, (unit, rows) in concepts.items()}}}


Q1F, Q2F, Q3F, KF = "2025-05-01", "2025-08-01", "2025-11-01", "2026-02-20"  # 各份報告的申報日
FY = [  # 會計年度 2025：直接申報 Q1～Q3 單季、9 個月累計、全年（第 4 季沒有單獨申報）
    fact("2025-01-01", "2025-03-31", 100, filed=Q1F), fact("2025-04-01", "2025-06-30", 110, filed=Q2F),
    fact("2025-07-01", "2025-09-30", 120, filed=Q3F), fact("2025-01-01", "2025-09-30", 330, filed=Q3F),
    fact("2025-01-01", "2025-12-31", 460, form="10-K", filed=KF),
]
OCF = [  # 現金流量表只給年初至今
    fact("2025-01-01", "2025-03-31", 10, filed=Q1F), fact("2025-01-01", "2025-06-30", 25, filed=Q2F),
    fact("2025-01-01", "2025-09-30", 45, filed=Q3F), fact("2025-01-01", "2025-12-31", 70, form="10-K", filed=KF),
]


def test_quarters_q4_and_cash_flow_are_derived():
    f = facts(Revenues=("USD", FY), NetCashProvidedByUsedInOperatingActivities=("USD", OCF),
              InventoryNet=("USD", [fact(None, "2025-12-31", 50, form="10-K")]))
    annual, quarterly = sec.periods_from_facts(f, date(2026, 3, 1))
    assert [q["end"] for q in quarterly] == ["2025-12-31", "2025-09-30", "2025-06-30", "2025-03-31"]
    q4 = quarterly[0]
    assert q4["revenue"] == 130, "第 4 季＝全年 460－9 個月 330"
    assert q4["ocf"] == 25, "第 4 季現金流＝全年 70－9 個月 45"
    assert quarterly[2]["ocf"] == 15, "第 2 季現金流＝6 個月 25－3 個月 10"
    assert q4["inventory"] == 50
    assert annual[0]["revenue"] == 460 and annual[0]["end"] == "2025-12-31"


def test_q4_pairs_annual_with_the_same_filing_cycle():
    """JCI 2023：年報 2024 年重編（出售事業）成 223.3，前三季累計 198.9 從沒重編（隔年同數字重報不算新版）。
    要配當年的原始年報 267.9，第 4 季＝69.0；拿最新的相減會變 24.4。"""
    rev = [fact("2022-10-01", "2023-06-30", 198.9, filed="2023-08-02"),
           fact("2022-10-01", "2023-06-30", 198.9, filed="2024-07-31"),
           fact("2022-10-01", "2023-09-30", 267.9, form="10-K", filed="2023-12-14"),
           fact("2022-10-01", "2023-09-30", 223.3, form="10-K", filed="2024-11-19")]
    _, q = sec.periods_from_facts(facts(Revenues=("USD", rev)), date(2024, 6, 1))
    assert round(q[0]["revenue"], 1) == 69.0


def test_q4_uses_restated_pair_when_nine_months_was_restated_too():
    """EXC 2021：分拆後前三季累計與全年都重編。配重編的那一對，才跟重編後的第 1～3 季同口徑。"""
    rev = [fact("2021-01-01", "2021-09-30", 270, filed="2021-11-01"),
           fact("2021-01-01", "2021-12-31", 360, form="10-K", filed="2022-02-25"),
           fact("2021-01-01", "2021-09-30", 135, filed="2022-11-02"),
           fact("2021-01-01", "2021-12-31", 179, form="10-K", filed="2023-02-14")]
    _, q = sec.periods_from_facts(facts(Revenues=("USD", rev)), date(2022, 6, 1))
    assert q[0]["revenue"] == 44


def test_q4_left_blank_when_no_same_cycle_annual():
    """JCI 2017：只剩隔兩年重編的全年，沒有同一輪的可配——那季留空，不放錯的數字。"""
    rev = [fact("2016-10-01", "2017-06-30", 220.4, filed="2017-08-03"),
           fact("2016-10-01", "2017-09-30", 228.3, form="10-K", filed="2019-11-21"),
           fact("2017-04-01", "2017-06-30", 76.8, filed="2017-08-03")]
    _, q = sec.periods_from_facts(facts(Revenues=("USD", rev)), date(2018, 6, 1))
    assert [r["end"] for r in q] == ["2017-06-30"], "第 4 季（2017-09-30）不收"


def test_concept_priority_beats_later_filing():
    """AMT：RevenueFromContractWithCustomer 只是非租賃收入，總營收是 Revenues，排前面的優先。"""
    f = facts(Revenues=("USD", [fact("2026-07-01", "2026-09-30", 2790)]),
              RevenueFromContractWithCustomerExcludingAssessedTax=(
                  "USD", [fact("2026-07-01", "2026-09-30", 200, filed="2026-12-01")]))
    _, quarterly = sec.periods_from_facts(f, date(2026, 12, 9))
    assert quarterly[0]["revenue"] == 2790


def test_financials_use_revenue_net_of_interest_not_fee_income():
    """AXP：RevenueFromContractWithCustomer 只是手續費 112.3 億，總營收（扣利息費用）200.6 億。"""
    f = facts(RevenueFromContractWithCustomerExcludingAssessedTax=("USD", [fact("2026-07-01", "2026-09-30", 112.3)]),
              RevenuesNetOfInterestExpense=("USD", [fact("2026-07-01", "2026-09-30", 200.6)]))
    _, quarterly = sec.periods_from_facts(f, date(2026, 12, 9))
    assert quarterly[0]["revenue"] == 200.6


def test_zero_revenue_facts_are_ignored():
    """PLXS：單季與 9 個月累計都標 0，全年－0 會把整年 49.6 億算成第 4 季。0 當作沒有，那季留空。"""
    rev = [fact("2025-09-28", "2026-07-04", 0, filed="2026-08-01"),
           fact("2026-04-05", "2026-07-04", 0, filed="2026-08-01"),
           fact("2025-09-28", "2026-10-03", 49.6, form="10-K", filed="2026-11-20")]
    annual, quarterly = sec.periods_from_facts(facts(RevenueFromContractWithCustomerExcludingAssessedTax=("USD", rev)),
                                               date(2026, 12, 9))
    assert quarterly == [] and annual[0]["revenue"] == 49.6


def test_implausible_quarter_is_dropped_but_real_swings_are_kept():
    """PLXS 單季標成幾萬元（年度 49.6 億）：那幾季與推出來＝全年的第 4 季都不收。MU 翻倍、SEDG 崩跌照收。"""
    rev = [fact("2025-10-01", "2025-12-31", 0.0001, filed="2026-02-01"),
           fact("2025-10-01", "2026-06-30", 0.0003, filed="2026-08-01"),
           fact("2026-04-01", "2026-06-30", 0.0001, filed="2026-08-01"),
           fact("2025-10-01", "2026-09-30", 49.6, form="10-K", filed="2026-11-20")]
    _, q = sec.periods_from_facts(facts(Revenues=("USD", rev)), date(2026, 12, 9))
    assert q == []
    swing = [fact("2025-10-01", "2025-12-31", 5, filed="2026-02-01"), fact("2026-01-01", "2026-03-31", 5, filed="2026-05-01"),
             fact("2026-04-01", "2026-06-30", 10, filed="2026-08-01"), fact("2025-10-01", "2026-06-30", 20, filed="2026-08-01"),
             fact("2025-10-01", "2026-09-30", 40, form="10-K", filed="2026-11-20")]
    _, q = sec.periods_from_facts(facts(Revenues=("USD", swing)), date(2026, 12, 9))
    assert [r["revenue"] for r in q] == [20, 10, 5, 5], "第 4 季 20＝平均一季 10 的 2 倍，照收"


def test_overlay_does_not_mix_yahoo_gross_profit_when_revenue_scope_differs():
    """IBKR：SEC 營收 19.1 億、Yahoo 31.2 億（範圍不同），Yahoo 的毛利不能拿來配 SEC 營收。"""
    sec_q = [{"start": "2026-07-01", "end": "2026-09-30", "revenue": 19.1e8}]
    yahoo_q = [_yahoo_q(2026, 3, 31.2e8, grossProfit=28.2e8, totalDebt=5e8)]
    _, quarterly, _, _ = us.overlay_sec(([], sec_q), [], yahoo_q, 12)
    assert quarterly[0]["grossProfit"] is None and quarterly[0]["grossMargin"] is None
    assert quarterly[0]["totalDebt"] == 5e8, "資產負債表欄位跟營收定義無關，照補"


def test_restatement_takes_latest_filing_and_8k_is_ignored():
    f = facts(Revenues=("USD", [fact("2026-07-01", "2026-09-30", 100, filed="2026-11-01"),
                                fact("2026-07-01", "2026-09-30", 105, form="10-Q/A", filed="2026-12-01"),
                                fact("2026-07-01", "2026-09-30", 999, form="8-K", filed="2026-12-05")]))
    _, quarterly = sec.periods_from_facts(f, date(2026, 12, 9))
    assert quarterly[0]["revenue"] == 105


def test_stale_or_foreign_filer_returns_none():
    assert sec.periods_from_facts({"facts": {"ifrs-full": {}}}, date(2026, 12, 9)) is None
    old = facts(Revenues=("USD", [fact("2024-07-01", "2024-09-30", 100)]))
    assert sec.periods_from_facts(old, date(2026, 12, 9)) is None, "一年多沒申報：照舊用 Yahoo"


def _yahoo_q(year, quarter, revenue, **fields):
    return {"year": year, "quarter": quarter, "periodEnd": "", "revenue": revenue, **fields}


def test_overlay_uses_sec_fills_from_yahoo_and_keeps_newer_yahoo_quarter():
    sec_q = [{"start": "2026-04-01", "end": "2026-06-30", "revenue": 200.0, "grossProfit": 80.0,
              "ocf": 50.0, "capex": 30.0}]
    yahoo_q = [_yahoo_q(2026, 3, 210.0), _yahoo_q(2026, 2, 201.0, totalDebt=999)]
    annual, quarterly, used, _ = us.overlay_sec(([], sec_q), [], yahoo_q, 12)
    assert used
    assert [(q["year"], q["quarter"]) for q in quarterly] == [(2026, 3), (2026, 2)], "Yahoo 比 SEC 新的季保留"
    q2 = quarterly[1]
    assert q2["revenue"] == 200 and q2["grossMargin"] == 40.0
    assert q2["capex"] == -30 and q2["fcf"] == 20, "capex 負數、fcf＝ocf＋capex，同台股"
    assert q2["totalDebt"] == 999, "SEC 沒有的欄位用 Yahoo 同一季補"


def test_overlay_keeps_sec_when_yahoo_disagrees_and_logs_it():
    """SEC 是官方申報，跟 Yahoo 對不上時照用 SEC，只在 log 記 SEC_DIFF 供抽查（HLT：Yahoo 錯）。"""
    sec_q = [{"start": "2026-07-01", "end": "2026-09-30", "revenue": 33.2e8}]
    yahoo_q = [_yahoo_q(2026, 3, 12.9e8)]
    _, quarterly, used, note = us.overlay_sec(([], sec_q), [], yahoo_q, 12)
    assert used and quarterly[0]["revenue"] == 33.2e8
    assert "SEC_DIFF" in note and "以 SEC 為準" in note


def test_sec_failure_keeps_previous_sec_history():
    existing = {"dataSource": "sec-edgar+yahoo-finance", "lastUpdated": "2026-12-01",
                "latest": {"revenue": 100, "pe": 10, "marketCap": 1},
                "historical": {"quarterly": [{"year": 2026, "quarter": 3, "revenue": 100}]},
                "nextEarningsDate": "2026-11-01"}
    fresh = {"lastUpdated": "2026-12-08", "latest": {"revenue": 90, "pe": 12, "pb": 3, "marketCap": 2},
             "historical": {"quarterly": [{"year": 2026, "quarter": 3, "revenue": 90}]},
             "nextEarningsDate": "2027-02-01"}
    out = us.keep_sec_history(existing, fresh)
    assert out["historical"] == existing["historical"], "季報年報不動"
    assert out["latest"]["revenue"] == 100 and out["latest"]["pe"] == 12 and out["latest"]["marketCap"] == 2
    assert out["nextEarningsDate"] == "2027-02-01" and out["lastUpdated"] == "2026-12-08"


def test_sec_merge_drops_stale_quarters_inside_the_sec_window():
    """SLDP：舊檔有上午舊規則抓的負營收季，這次 SEC 沒收那一季——不能留舊值；SEC 範圍以前的舊季照留。"""
    q = lambda y, n, end, rev: {"year": y, "quarter": n, "periodEnd": end, "revenue": rev}  # noqa: E731
    existing = {"financialCurrency": "USD", "dataSource": "sec-edgar+yahoo-finance", "historical": {"annual": [], "quarterly": [
        q(2026, 3, "2026-09-30", 1.2), q(2026, 2, "2026-06-30", -1.0), q(2015, 4, "2015-12-31", 9.0)]}}
    fresh = {"financialCurrency": "USD", "dataSource": "sec-edgar+yahoo-finance", "historical": {"annual": [], "quarterly": [
        q(2026, 3, "2026-09-30", 1.2), q(2026, 1, "2026-03-31", 3.0), q(2016, 1, "2016-03-31", 8.0)]}}
    rows = us.merge_us_output(existing, fresh)["historical"]["quarterly"]
    assert [(r["year"], r["quarter"]) for r in rows] == [(2026, 3), (2026, 1), (2016, 1), (2015, 4)]


def test_yahoo_merge_still_keeps_quarters_the_source_no_longer_returns():
    """Yahoo 來源（日韓、外國公司）照舊：這次沒回的季不清掉。"""
    q = lambda y, n, end: {"year": y, "quarter": n, "periodEnd": end, "revenue": 1.0}  # noqa: E731
    existing = {"financialCurrency": "JPY", "dataSource": "yahoo-finance",
                "historical": {"annual": [], "quarterly": [q(2026, 1, "2026-06-30")]}}
    fresh = {"financialCurrency": "JPY", "dataSource": "yahoo-finance",
             "historical": {"annual": [], "quarterly": [q(2026, 3, "2026-12-31"), q(2025, 4, "2026-03-31")]}}
    rows = us.merge_us_output(existing, fresh)["historical"]["quarterly"]
    assert (2026, 1) in [(r["year"], r["quarter"]) for r in rows]
