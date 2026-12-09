"""美股名單：一律讀 stock_map 的 companies-all.json，不讀手寫清單。

回歸背景（2026-09-11）：美股爬蟲讀的是 5/27 手寫的 `us-tickers.json`（198 檔），
之後新增分析的 432 家美股**從來沒抓過財報**——公司頁、AI 分析、持股健檢全部無資料，零錯誤訊息。
"""

import json
from pathlib import Path

import pytest

from finance_tools.us_financials import fetch_us_financials as us


def _roster(tmp_path, monkeypatch, codes):
    path = tmp_path / "companies-all.json"
    path.write_text(json.dumps(codes), encoding="utf-8")
    monkeypatch.setattr(us, "resolve_companies_all_path", lambda: str(path))


def _big_us(n=us.ROSTER_MIN_US):
    return {f"U{chr(65 + i // 26 % 26)}{chr(65 + i % 26)}{chr(65 + i // 676)}": {"name": "x"} for i in range(n)}


def test_roster_takes_us_codes_only(tmp_path, monkeypatch):
    codes = {**_big_us(), "AAPL": {}, "BRK-B": {}, "JPM": {},
             "2330": {}, "0050": {"isETF": True}, "7203.JP": {}, "005930.KS": {}, "SPY": {"isETF": True}}
    _roster(tmp_path, monkeypatch, codes)
    got = set(us.load_us_roster())
    assert {"AAPL", "BRK-B", "JPM"} <= got, "美股（含 BRK-B 這種帶連字號的）都要在"
    assert not got & {"2330", "0050", "7203.JP", "005930.KS", "SPY"}, "台股、日韓、ETF 不在美股名單"


def test_truncated_roster_refuses_to_run(tmp_path, monkeypatch):
    """名單殘缺時整批不跑——拿半份名單去跑，後面的清孤兒會把一半的檔刪掉。"""
    _roster(tmp_path, monkeypatch, _big_us(us.ROSTER_MIN_US - 1))
    with pytest.raises(RuntimeError, match="殘缺"):
        us.load_us_roster()


def test_missing_roster_refuses_to_run(monkeypatch):
    monkeypatch.setattr(us, "resolve_companies_all_path", lambda: None)
    with pytest.raises(RuntimeError, match="companies-all.json"):
        us.load_us_roster()


def test_prune_removes_files_not_on_the_roster(tmp_path, monkeypatch):
    """5/27 塞進來的測試檔（ASML、TSM）不在名單上，要清掉；名單上的一檔都不能碰。"""
    monkeypatch.setattr(us, "OUTPUT_DIR", tmp_path)
    for code in ("AAPL", "JPM", "ASML", "TSM"):
        (tmp_path / f"{code}.json").write_text("{}")
    (tmp_path / ".JPM_x.json.tmp").write_text("{}")

    assert us.prune_orphans(["AAPL", "JPM"]) == ["ASML", "TSM"]
    assert sorted(p.name for p in tmp_path.glob("*.json")) == ["AAPL.json", "JPM.json"]


def test_prune_refuses_when_too_many_would_go(tmp_path, monkeypatch):
    """一次要刪超過 max(20, 2%) → 視為名單殘缺，整批不刪。"""
    monkeypatch.setattr(us, "OUTPUT_DIR", tmp_path)
    for i in range(30):
        (tmp_path / f"X{i}.json").write_text("{}")
    assert us.prune_orphans([]) == []
    assert len(list(tmp_path.glob("*.json"))) == 30


def test_prune_dry_run_deletes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(us, "OUTPUT_DIR", tmp_path)
    (tmp_path / "TSM.json").write_text("{}")
    assert us.prune_orphans([], dry_run=True) == ["TSM"]
    assert (tmp_path / "TSM.json").exists()


def test_the_hand_written_list_is_gone_from_the_code_path():
    """不得再有任何程式讀 us-tickers.json——那份清單就是 432 家沒財報的病根。"""
    src = Path(us.__file__).read_text(encoding="utf-8")
    assert "US_TICKERS_FILE" not in src and "load_us_topic_codes" not in src


def test_us_workflow_fetches_the_roster_before_running():
    root = Path(__file__).resolve().parents[2]
    wf = (root / ".github/workflows/update-us-financials.yml").read_text(encoding="utf-8")
    assert wf.index("fetch-roster") < wf.index("fetch_us_financials.py"), \
        "沒先抓名單，load_us_roster 會直接拋出（CI 上沒有隔壁的 stock_map）"


# ── 日韓（2026-12-08）：同一支程式、各自目錄與名單下界 ─────────────────────


def test_market_of_and_yahoo_tickers():
    assert us.market_of("NVDA") == "us" and us.market_of("BRK-B") == "us"
    assert us.market_of("7203.JP") == "jp" and us.market_of("285A.JP") == "jp"
    assert us.market_of("000660.KS") == "kr" and us.market_of("0126Z0.KS") == "kr"
    assert us.market_of("247540.KQ") == "kr"
    assert us.market_of("2330") is None and us.market_of("0050") is None
    assert us.yahoo_tickers("7203.JP") == ["7203.T"]
    assert us.yahoo_tickers("000660.KS") == ["000660.KS", "000660.KQ"]
    assert us.yahoo_tickers("247540.KQ") == ["247540.KQ", "247540.KS"]


def test_jp_kr_roster_and_lower_bound(tmp_path, monkeypatch):
    jp = {f"{1000 + i}.JP": {} for i in range(us.MARKETS["jp"]["min"])}
    kr = {f"{100000 + i}.KS": {} for i in range(us.MARKETS["kr"]["min"] - 1)}
    _roster(tmp_path, monkeypatch, {**jp, **kr, "285A.JP": {}, "1306.JP": {"isETF": True}, "AAPL": {}, "2330": {}})
    got = us.load_roster("jp")
    assert "285A.JP" in got and "1306.JP" not in got and "AAPL" not in got
    with pytest.raises(RuntimeError, match="殘缺"):
        us.load_roster("kr")


def test_prune_only_touches_its_own_market_dir(tmp_path):
    jp_dir = tmp_path / "jp"
    jp_dir.mkdir()
    (jp_dir / "7203.JP.json").write_text("{}")
    (jp_dir / "9999.JP.json").write_text("{}")
    assert us.prune_orphans(["7203.JP"], out_dir=jp_dir) == ["9999.JP"]
    assert (jp_dir / "7203.JP.json").exists()


def _col(values):
    import pandas as pd
    return pd.Series(values)


def test_extras_match_tw_field_names_and_signs():
    """欄位名稱與正負號跟台股一致：前端成長品質、財務健康四個市場共用同一份元件。"""
    import pandas as pd
    date = pd.Timestamp("2026-09-30")
    income = _col({"Total Revenue": 1000.0, "Gross Profit": 400.0, "Operating Income": 100.0,
                   "Net Income": 80.0, "Cost Of Revenue": 600.0, "Research And Development": 50.0,
                   "Pretax Income": 110.0, "Tax Provision": 30.0})
    cash = pd.DataFrame({date: {"Capital Expenditure": -120.0, "Free Cash Flow": 99.0, "Operating Cash Flow": 150.0}})
    bal = pd.DataFrame({date: {"Inventory": 300.0, "Cash And Cash Equivalents": 90.0, "Receivables": 70.0,
                               "Current Assets": 500.0, "Current Liabilities": 200.0,
                               "Total Liabilities Net Minority Interest": 400.0, "Total Assets": 1000.0}})
    row = us._income_row(income)
    us.add_extras(row, date, income, cash, bal, 91.25)
    us.apply_fx([row], 0.5)
    n = row["native"]
    assert n["capex"] == -120 and row["capex"] == -60, "資本支出為負數，同台股"
    assert n["fcf"] == 30, "fcf＝ocf＋capex（同台股定義），不用 Yahoo 的 99"
    assert n["ocf"] == 150 and n["preTaxIncome"] == 110 and n["incomeTax"] == 30
    assert n["accountsReceivable"] == 70 and n["researchAndDevelopment"] == 50 and row["cashAndEquivalents"] == 45
    assert row["currentRatio"] == 250.0 and row["debtRatio"] == 40.0, "比率是％，同台股"
    assert "totalDebt" not in row and "totalDebt" not in n, "沒給的欄位不寫鍵"
    assert row["inventoryDays"] == round(300 / 600 * 91.25, 1)


def test_bank_without_current_items_has_no_current_ratio():
    import pandas as pd
    date = pd.Timestamp("2026-09-30")
    income = _col({"Total Revenue": 1000.0})
    bal = pd.DataFrame({date: {"Total Liabilities Net Minority Interest": 900.0, "Total Assets": 1000.0}})
    row = us.add_extras(us._income_row(income), date, income, None, bal, 91.25)
    assert "currentRatio" not in row and row["debtRatio"] == 90.0


def test_revenue_fallback_order():
    """2026-12-08 起 Yahoo 不給 Total Revenue。毛利＋成本優先；Operating Revenue 只是部分營收，最後才用。"""
    # HLT 2026Q3 實際：Operating Revenue 12.9 億、毛利 11.0、成本 22.2；SEC 總營收 33.2 億
    hlt = us._income_row(_col({"Operating Revenue": 12.9e8, "Gross Profit": 11.0e8, "Cost Of Revenue": 22.2e8}))
    assert hlt["native"]["revenue"] == 33.2e8 and hlt["grossMargin"] == round(11.0 / 33.2 * 100, 2)
    total = us._income_row(_col({"Total Revenue": 50.0, "Operating Revenue": 10.0, "Gross Profit": 20.0, "Cost Of Revenue": 30.0}))
    assert total["native"]["revenue"] == 50
    bank = us._income_row(_col({"Operating Revenue": 1000.0}))
    assert bank["native"]["revenue"] == 1000, "沒有毛利或成本（銀行）才用 Operating Revenue"


def test_merge_keeps_old_extras_when_this_run_missed_them():
    old = {"periodBasis": us.PERIOD_BASIS, "financialCurrency": "USD", "nextEarningsDate": "2026-01-01",
           "historical": {"annual": [], "quarterly": [
               {"year": 2026, "quarter": 3, "native": {"revenue": 10, "inventory": 5}, "inventoryDays": 40.0}]}}
    fresh = {"periodBasis": us.PERIOD_BASIS, "financialCurrency": "USD", "fxRateToUSD": 1.0,
             "historical": {"annual": [], "quarterly": [{"year": 2026, "quarter": 3, "native": {"revenue": 11}}]}}
    q = us.merge_us_output(old, fresh)
    row = q["historical"]["quarterly"][0]
    assert row["native"] == {"revenue": 11, "inventory": 5} and row["inventory"] == 5
    assert row["inventoryDays"] == 40.0
    assert "nextEarningsDate" not in q, "這次沒抓到財報日就不留舊日期"


# ── 每週只抓到期的（2026-12-09）──────────────────────────────────────────


def _write(tmp_path, code, data):
    (tmp_path / f"{code}.json").write_text(json.dumps(data), encoding="utf-8")
    return tmp_path / f"{code}.json"


def test_is_due_rules(tmp_path):
    from datetime import date
    today = date(2026, 12, 9)
    q = lambda end: {"historical": {"quarterly": [{"year": 2026, "quarter": 3, "periodEnd": end}]}}  # noqa: E731
    assert us.is_due(tmp_path / "NEW.json", today) == (True, "新公司")
    assert us.is_due(_write(tmp_path, "FRESH", q("2026-09-30")), today)[0] is False, "季末 70 天、財報日還沒到：不抓"
    assert us.is_due(_write(tmp_path, "STALE", q("2026-06-30")), today)[0] is True, "季末 162 天還沒下一季：抓"
    assert us.is_due(_write(tmp_path, "DATE", {**q("2026-09-30"), "nextEarningsDate": "2026-12-08"}), today)[0] is True
    assert us.is_due(_write(tmp_path, "LATER", {**q("2026-09-30"), "nextEarningsDate": "2027-02-04"}), today)[0] is False
    assert us.is_due(_write(tmp_path, "ANNUAL", {"historical": {"annual": [{"year": 2026, "periodEnd": "2026-03-31"}]}}), today)[0] is False
    assert us.is_due(_write(tmp_path, "OLDANN", {"historical": {"annual": [{"year": 2025, "periodEnd": "2025-06-30"}]}}), today)[0] is True
    (tmp_path / "BROKEN.json").write_text("{", encoding="utf-8")
    assert us.is_due(tmp_path / "BROKEN.json", today) == (True, "檔案讀不回來")


def test_due_only_still_prunes_against_the_full_roster(tmp_path, monkeypatch):
    """只抓到期的那幾家時，清孤兒仍要用完整名單——否則沒到期的全被當孤兒刪掉。"""
    monkeypatch.setattr(us, "OUTPUT_DIR", tmp_path)
    for code in ("AAPL", "JPM", "GONE"):
        (tmp_path / f"{code}.json").write_text("{}")
    assert us.run_market("us", [], 0, True, roster=["AAPL", "JPM"]) == 0
    assert sorted(p.stem for p in tmp_path.glob("*.json")) == ["AAPL", "JPM"]
