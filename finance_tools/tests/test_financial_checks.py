"""財報數字檢查（financial_checks）：不可能的清掉、可疑的只列清單。台股與美日韓同一套。"""

from datetime import date

from finance_tools.core import financial_checks as fc


def q(year, quarter, revenue, **kw):
    return {"year": year, "quarter": quarter, "revenue": revenue, **kw}


def test_audit_lists_negative_revenue_and_gross_profit_above_revenue_without_changing_data():
    """富邦金 2022Q4 淨收益 -311 億、投資公司營收負數、小公司毛利大於營收都可能是真的：只列清單，資料不動。"""
    data = {"companyCode": "X", "historical": {"annual": [], "quarterly": [
        q(2026, 4, 12.6, grossProfit=13.65, grossMargin=108.33), q(2026, 2, -1.0)]}}
    before = repr(data)
    fields = {i["field"] for i in fc.audit(data, date(2026, 12, 9))}
    assert fields == {"grossProfit", "revenue"}
    assert repr(data) == before, "audit 不改資料"
    assert not hasattr(fc, "sanitize"), "不自動清除申報數字"


def test_audit_flags_quarter_equal_to_full_year_and_year_sum_mismatch():
    """PLXS：第 4 季＝全年 49.6（平均一季 12.4 的 4 倍）；四季加總也對不上全年。"""
    data = {"companyCode": "PLXS", "historical": {
        "annual": [{"year": 2026, "revenue": 49.6}],
        "quarterly": [q(2026, 4, 49.6), q(2026, 3, 12.0), q(2026, 2, 12.0), q(2026, 1, 12.0)]}}
    msgs = [i["message"] for i in fc.audit(data, date(2026, 12, 9))]
    assert any("4.00 倍" in m for m in msgs)
    assert any("四季加總" in m for m in msgs)


def test_audit_leaves_real_swings_alone():
    """MU 營收翻倍、SEDG 崩跌都是真的，不列。"""
    data = {"historical": {"annual": [{"year": 2026, "revenue": 1600}],
                           "quarterly": [q(2026, 4, 542, periodEnd="2026-11-30"), q(2026, 3, 415),
                                         q(2026, 2, 400), q(2026, 1, 243)]}}
    assert fc.audit(data, date(2026, 12, 9)) == []


def test_audit_flags_stale_data():
    data = {"historical": {"annual": [], "quarterly": [q(2026, 1, 1.0, periodEnd="2026-03-31")]}}
    assert "沒有新季" in fc.audit(data, date(2026, 12, 9))[0]["message"]
