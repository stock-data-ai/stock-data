"""融資開放資料（domains/margin_open_data）：解析、上市日期判斷、快照寫不寫。全部離線。

上市日期判斷 2026-12 從 stock_map test_methods/financial-pipeline/margin-ratio.test.mjs 搬來。
"""
import pytest

from finance_tools.domains.margin_open_data import fetcher, tasks


def twse_row(code, **kw):
    row = {"股票代號": code, "融資前日餘額": "100", "融資買進": "", "融資賣出": "5", "融資現金償還": "",
           "融資今日餘額": "95", "融資限額": "1,000", "融券今日餘額": "", "融券限額": "1000"}
    row.update(kw)
    return row


def test_parse_twse_blank_is_none_and_keeps_non_stocks():
    out = fetcher.parse_twse([twse_row("2330"), twse_row("00400A", 融資今日餘額="1,157")])
    assert out["2330"]["buy"] is None and out["2330"]["sell"] == 5.0 and out["2330"]["limit"] == 1000.0
    assert out["2330"]["shortBal"] is None
    assert out["00400A"]["bal"] == 1157.0


def test_parse_tpex_single_date_required():
    rows = [{"Date": "1151201", "SecuritiesCompanyCode": "6488", "MarginPurchaseBalance": "10", "ShortConvering": "2"}]
    day, out = fetcher.parse_tpex(rows)
    assert day == "2026-12-01" and out["6488"]["bal"] == 10.0 and out["6488"]["shortBuy"] == 2.0
    with pytest.raises(ValueError):
        fetcher.parse_tpex(rows + [{"Date": "1151130", "SecuritiesCompanyCode": "1"}])
    with pytest.raises(ValueError):
        fetcher.parse_tpex([])


def test_parse_tpex_month_sums_brokers_and_converts_roc_month():
    assert fetcher.parse_tpex_month([{"Month": "11509", "MonthlyAverageMarginPurchaseBalance": "100"},
                                     {"Month": "11509", "MonthlyAverageMarginPurchaseBalance": "50"}]) == ("2026-09", 150)
    assert fetcher.parse_tpex_month([{"Month": "11509", "MonthlyAverageMarginPurchaseBalance": "1"},
                                     {"Month": "11508", "MonthlyAverageMarginPurchaseBalance": "1"}]) == (None, None)


def _norm(prev, bal):
    return {"prev": prev, "buy": 0.0, "sell": 0.0, "repay": 0.0, "bal": bal, "limit": 1.0}


def _snap(date, twse_bal):
    return {"date": date, "twse": {c: [0, 0, 0, 0, b, 1] for c, b in twse_bal.items()}}


def test_twse_freshness_next_same_gap():
    # 上市開放資料沒有日期：前日餘額對上上一份＝下一天、今日餘額對上＝還沒更新
    new = {"1101": _norm(100, 105), "2330": _norm(200, 180)}
    assert tasks.twse_freshness(new, _snap("d", {"1101": 100, "2330": 200})["twse"])[0] == "next"
    assert tasks.twse_freshness(new, _snap("d", {"1101": 105, "2330": 180})["twse"])[0] == "same"
    assert tasks.twse_freshness(new, _snap("d", {"1101": 999, "2330": 999})["twse"])[0] == "gap"
    # 只看個股：ETF 對不上不影響判斷
    new["0050"] = _norm(1, 1)
    assert tasks.twse_freshness(new, _snap("d", {"1101": 100, "2330": 200, "0050": 999})["twse"])[0] == "next"


def test_twse_freshness_tolerates_fractional_tail():
    # 交易所公布整數張；容許 0.5 張誤差
    new = {"1101": _norm(100, 105), "2330": _norm(200, 180)}
    old = {"1101": [0, 0, 0, 0, 100.001, 1], "2330": [0, 0, 0, 0, 200.4, 1]}
    assert tasks.twse_freshness(new, old)[0] == "next"


def test_build_writes_only_a_new_complete_day():
    twse = {"1101": _norm(100, 105), "2330": _norm(200, 180)}
    tpex = {"6488": _norm(10, 12)}
    prev = _snap("2026-11-30", {"1101": 100, "2330": 200})
    out, _ = tasks.build(prev, twse, "2026-12-01", tpex, ("2026-11", 1.5e11), "now")
    assert (out["date"], out["twseCheck"], out["twseMatch"]) == ("2026-12-01", "next", 1.0)
    assert out["twse"]["1101"] == [100, 0, 0, 0, 105, 1] and isinstance(out["twse"]["1101"][0], int)
    assert out["tpexMonth"] == {"month": "2026-11", "total": 1.5e11}
    # 上櫃沒換日（休市或還沒公布）→ 不寫
    assert tasks.build(prev, twse, "2026-11-30", tpex, (None, None), "now")[0] is None
    # 上櫃換日但上市還停在上一份 → 不寫，等下一班
    stale = _snap("2026-11-30", {"1101": 105, "2330": 180})
    assert tasks.build(stale, twse, "2026-12-01", tpex, (None, None), "now")[0] is None
    # 第一次、對不上都照寫（stock_map 會依 twseCheck 警告）
    assert tasks.build(None, twse, "2026-12-01", tpex, (None, None), "now")[0]["twseCheck"] == "first"
    assert tasks.build(_snap("2026-11-27", {"1101": 1, "2330": 1}), twse, "2026-12-01", tpex, (None, None),
                       "now")[0]["twseCheck"] == "gap"
    with pytest.raises(ValueError):
        tasks.build(prev, {}, "2026-12-01", tpex, (None, None), "now")
