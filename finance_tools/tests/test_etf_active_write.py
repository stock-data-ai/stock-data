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
