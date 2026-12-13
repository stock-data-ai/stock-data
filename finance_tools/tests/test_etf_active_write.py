"""主動式 ETF 寫入：只留股票、只收新的日期（2026-12-09 假異動事件）。"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "etf_Crawler"))
from etf_utils import active_stocks_only, is_non_stock, write_holdings_update  # noqa: E402

STOCK = {"name": "台積電", "weight": 9.5, "shares": 1000, "code": "2330"}


def _etf(tmp_path, code, last, history):
    p = tmp_path / f"{code}.json"
    p.write_text(json.dumps({"code": code, "lastUpdated": last, "topHoldings": history[last],
                             "holdingsHistory": history}, ensure_ascii=False))
    return p


def test_non_stock_rows_are_futures_cash_and_margin_only():
    for row in [{"name": "台指期貨"}, {"name": "TAIEX FUTURES 16DEC26 FTZ6"}, {"name": "CASH"},
                {"name": "USD CASH"}, {"name": "MARGIN", "foreignCode": "M_HKD"}, {"name": "x", "foreignCode": "202612TX"},
                {"name": "AFTER DEDUCTING SECURITIES PURCHASES AMOUNT"}]:
        assert is_non_stock(row), row
    # 真的股票：存託憑證、名稱含「選擇權」的公司
    for row in [STOCK, {"name": "ARM HOLDINGS AMERICAN DEPOSITARY S"}, {"name": "芝加哥選擇權交易所全球市場公", "foreignCode": "CBOE US"}]:
        assert not is_non_stock(row), row


def test_active_keeps_only_stocks_with_weight():
    rows = [STOCK, {"name": "台指期貨", "weight": 4.58, "shares": 1533}, {"name": "中砂", "weight": 0.0, "shares": 1000, "code": "1560"}]
    assert active_stocks_only(rows) == [STOCK]


def test_active_never_overwrites_a_date_it_already_has(tmp_path):
    p = _etf(tmp_path, "00981A", "2026-12-08", {"2026-12-08": [STOCK]})
    # 備援拿「昨天」回來、格式還不一樣：不可蓋掉官網已存好的那天
    other = [{**STOCK, "weight": 9.4}, {"name": "台指期貨", "weight": 4.58, "shares": 1533}]
    assert write_holdings_update(p, "00981A", other, "2026-12-08") == "unchanged"
    data = json.loads(p.read_text())
    assert data["holdingsHistory"] == {"2026-12-08": [STOCK]}
    assert "2026-12-09" not in data["holdingsHistory"]          # 也不抄成今天


def test_active_new_date_is_written_stocks_only(tmp_path):
    p = _etf(tmp_path, "00981A", "2026-12-08", {"2026-12-08": [STOCK]})
    new = [{**STOCK, "weight": 9.6}, {"name": "CASH", "weight": 13.1, "shares": 1}]
    assert write_holdings_update(p, "00981A", new, "2026-12-09") is True
    data = json.loads(p.read_text())
    assert data["lastUpdated"] == "2026-12-09"
    assert [h["name"] for h in data["holdingsHistory"]["2026-12-09"]] == ["台積電"]


def test_passive_keeps_futures(tmp_path):
    # 被動式照舊：期貨曝險在產業分佈要用
    fut = {"name": "臺股期貨", "weight": 1.2, "shares": 10}
    p = _etf(tmp_path, "0050", "2026-12-08", {"2026-12-08": [STOCK]})
    assert write_holdings_update(p, "0050", [STOCK, fut], "2026-12-09") is True
    assert len(json.loads(p.read_text())["holdingsHistory"]["2026-12-09"]) == 2


def test_finmind_backfills_missed_day_before_newest(tmp_path, monkeypatch):
    # 00996A（2026-12-10 事件）：前一晚 FinMind 還沒出、官網 403，隔晚要先補漏掉的那天再寫最新一天
    import fetch_active_etf_finmind as fm
    p = _etf(tmp_path, "00996A", "2026-12-08", {"2026-12-08": [STOCK]})
    days = [("2026-12-08", [{**STOCK, "weight": 1.0}]),
            ("2026-12-09", [{**STOCK, "weight": 9.7}]),
            ("2026-12-10", [{**STOCK, "weight": 9.9}])]
    monkeypatch.setattr(fm, "ETF_DATA_DIR", tmp_path)
    monkeypatch.setattr(fm, "finmind_token", lambda: "x")
    monkeypatch.setattr(fm, "fetch_holdings", lambda code: days)
    monkeypatch.setattr(sys, "argv", ["x", "00996A"])
    try:
        fm.main()
    except SystemExit as e:
        assert e.code == 0
    data = json.loads(p.read_text())
    assert data["lastUpdated"] == "2026-12-10"
    assert data["holdingsHistory"]["2026-12-08"] == [STOCK]          # 已有的不覆寫
    assert data["holdingsHistory"]["2026-12-09"][0]["weight"] == 9.7
    assert data["topHoldings"][0]["previousWeight"] == 9.7           # 跟補上的那天比，不是更早的


def test_runner_flags_missing_previous_trading_day(tmp_path, monkeypatch):
    import run_active_etf as r
    monkeypatch.setattr(r, "ETF_DIR", tmp_path)
    _etf(tmp_path, "00982A", "2026-12-11", {"2026-12-09": [STOCK], "2026-12-11": [STOCK]})
    _etf(tmp_path, "00981A", "2026-12-11", {"2026-12-10": [STOCK], "2026-12-11": [STOCK]})
    assert r.missing_prev_day(["00982A", "00981A"], "2026-12-11") == ["00982A"]


def test_finmind_lagged_expects_previous_trading_day(tmp_path, monkeypatch):
    # 00996A 只靠 FinMind，21:00 時只到前一天：應有日期晚一天，拿到前一天就不算缺
    import run_active_etf as r
    monkeypatch.setattr(r, "ETF_DIR", tmp_path)
    _etf(tmp_path, "00996A", "2026-12-10", {"2026-12-09": [STOCK], "2026-12-10": [STOCK]})
    _etf(tmp_path, "00981A", "2026-12-10", {"2026-12-09": [STOCK], "2026-12-10": [STOCK]})
    assert r.expected_date("00996A", "2026-12-11") == "2026-12-10"
    assert r.pending(["00996A", "00981A"], "2026-12-11") == ["00981A"]


def test_passive_unchanged_source_writes_no_run_date_snapshot(tmp_path):
    # 2026-12-12／13：被動式週末跑、官網還沒更新，以前用執行日抄一份相同快照，
    # 異動分頁拿週日比週六，整週顯示「沒有異動」
    p = _etf(tmp_path, "00882", "2026-12-09", {"2026-12-09": [STOCK]})
    assert write_holdings_update(p, "00882", [dict(STOCK)], "2026-12-09") == "unchanged"
    assert list(json.loads(p.read_text())["holdingsHistory"]) == ["2026-12-09"]


def test_passive_expected_date_allows_one_day_publish_lag():
    # 官網隔一個交易日才放持股：週日（最近交易日 12-11）拿到週四 12-10 就算到；海外型再前一天
    import run_passive_etf as r
    taiwan, overseas = type("M", (), {})(), type("M", (), {"PASSIVE_LAGGED": {"00882"}})()
    owner = {"00904": ("台新", taiwan), "00882": ("中信", overseas)}
    assert r.expected_date("00904", owner, "2026-12-11") == "2026-12-10"
    assert r.expected_date("00882", owner, "2026-12-11") == "2026-12-09"


def test_cmoney_fallback_only_for_listed_issuer_and_pending(tmp_path, monkeypatch):
    # 2026-12-13：國泰官網 403，改用 CMoney 補；其他投信不走 CMoney
    import sys as _sys
    import types
    import run_passive_etf as r
    fake = types.ModuleType("fetch_etf_holdings_cmoney")
    fake.fetch_all_dates = lambda code: {"2026-12-11": [dict(STOCK)]}
    monkeypatch.setitem(_sys.modules, "fetch_etf_holdings_cmoney", fake)
    monkeypatch.setattr(r, "ETF_DIR", tmp_path)
    monkeypatch.setattr(r, "current_date", lambda c: json.loads((tmp_path / f"{c}.json").read_text())["lastUpdated"])
    monkeypatch.setattr(r.time, "sleep", lambda s: None)
    mod = type("M", (), {})()
    owner = {"00878": ("國泰", mod), "00904": ("台新", mod)}
    for c in owner:
        _etf(tmp_path, c, "2026-12-04", {"2026-12-04": [STOCK]})
    failed = {"00878": "例外：403", "00904": "官網沒有回持股"}
    assert r.cmoney_fallback(["00878", "00904"], owner, "2026-12-11", failed) == ["00878"]
    assert failed == {"00904": "官網沒有回持股"}
    assert json.loads((tmp_path / "00878.json").read_text())["lastUpdated"] == "2026-12-11"
