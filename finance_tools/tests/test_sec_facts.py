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


FY = [  # 會計年度 2025：直接申報 Q1～Q3 單季、9 個月累計、全年（第 4 季沒有單獨申報）
    fact("2025-01-01", "2025-03-31", 100), fact("2025-04-01", "2025-06-30", 110),
    fact("2025-07-01", "2025-09-30", 120), fact("2025-01-01", "2025-09-30", 330),
    fact("2025-01-01", "2025-12-31", 460, form="10-K", filed="2026-02-20"),
]
OCF = [  # 現金流量表只給年初至今
    fact("2025-01-01", "2025-03-31", 10), fact("2025-01-01", "2025-06-30", 25),
    fact("2025-01-01", "2025-09-30", 45), fact("2025-01-01", "2025-12-31", 70, form="10-K"),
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


def test_concept_priority_beats_later_filing():
    """AMT：RevenueFromContractWithCustomer 只是非租賃收入，總營收是 Revenues，排前面的優先。"""
    f = facts(Revenues=("USD", [fact("2026-07-01", "2026-09-30", 2790)]),
              RevenueFromContractWithCustomerExcludingAssessedTax=(
                  "USD", [fact("2026-07-01", "2026-09-30", 200, filed="2026-12-01")]))
    _, quarterly = sec.periods_from_facts(f, date(2026, 12, 9))
    assert quarterly[0]["revenue"] == 2790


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


def _yahoo_q(year, quarter, revenue, **native):
    return {"year": year, "quarter": quarter, "periodEnd": "", "native": {"revenue": revenue, **native},
            "revenue": revenue}


def test_overlay_uses_sec_fills_from_yahoo_and_keeps_newer_yahoo_quarter():
    sec_q = [{"start": "2026-04-01", "end": "2026-06-30", "revenue": 200.0, "costOfRevenue": 120.0,
              "ocf": 50.0, "capex": 30.0}]
    yahoo_q = [_yahoo_q(2026, 3, 210.0), _yahoo_q(2026, 2, 201.0, totalDebt=999)]
    annual, quarterly, used, _ = us.overlay_sec(([], sec_q), [], yahoo_q, 12)
    assert used
    assert [(q["year"], q["quarter"]) for q in quarterly] == [(2026, 3), (2026, 2)], "Yahoo 比 SEC 新的季保留"
    q2 = quarterly[1]
    assert q2["native"]["revenue"] == 200 and q2["grossMargin"] == 40.0
    assert q2["native"]["capex"] == -30 and q2["native"]["fcf"] == 20, "capex 負數、fcf＝ocf＋capex，同台股"
    assert q2["native"]["totalDebt"] == 999, "SEC 沒有的欄位用 Yahoo 同一季補"


def test_overlay_falls_back_to_yahoo_when_revenue_disagrees():
    sec_q = [{"start": "2026-04-01", "end": "2026-06-30", "revenue": 20.0}]
    yahoo_q = [_yahoo_q(2026, 2, 279.0)]
    _, quarterly, used, note = us.overlay_sec(([], sec_q), [], yahoo_q, 12)
    assert not used and quarterly is yahoo_q and "對不上" in note
