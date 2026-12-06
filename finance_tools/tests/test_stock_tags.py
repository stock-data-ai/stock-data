"""個股標籤（finance_tools/scripts/generate_stock_tags.py）：期貨清單解析、質押門檻、下市清除。全部離線。

EPS 成長判準與 stock_map 前端的跨語言比對在 stock_map test_methods/financial-pipeline/consumer.test.mjs。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import generate_stock_tags as g  # noqa: E402


def test_futures_list_csv_keeps_four_digit_codes_only():
    raw = ("﻿股票期貨商品代碼,標的證券,證券代號,標的證券簡稱,標的證券種類\n"
           "CAF,南亞塑膠工業股份有限公司,1303,南亞,上市普通股標的證券\n"
           "NYF,元大台灣50,0050,元大台灣50,ETF\n"
           "ZZF,國泰永續高股息,00878,國泰永續高股息,ETF\n").encode("utf-8")
    assert g.parse_futures_codes(raw) == {"1303", "0050"}


def test_futures_list_json_still_accepted():
    raw = json.dumps([{"StockCode": "2330"}, {"StockCode": "006208"}]).encode("utf-8")
    assert g.parse_futures_codes(raw) == {"2330"}


def test_board_pledge_threshold_read_from_stock_map_file(tmp_path, monkeypatch):
    f = tmp_path / "board-pledge.json"
    f.write_text('{"alertPct": 30}', encoding="utf-8")
    monkeypatch.setenv("BOARD_PLEDGE_FILE", str(f))
    g.board_pledge_alert_pct.cache_clear()
    hi = {"insiderHoldingsRecent": {"boardTotals": {"pledgePct": 30}}}
    lo = {"insiderHoldingsRecent": {"boardTotals": {"pledgePct": 29.9}}}
    na = {"insiderHoldingsRecent": {"boardTotals": {"pledgePct": None}}}  # 算不出來不是沒質押
    assert g.TAG_BOARD_PLEDGE_HIGH in g.compute_financial_tags(hi)
    assert g.TAG_BOARD_PLEDGE_HIGH not in g.compute_financial_tags(lo)
    assert g.TAG_BOARD_PLEDGE_HIGH not in g.compute_financial_tags(na)
    g.board_pledge_alert_pct.cache_clear()


def test_drop_delisted_removes_codes_not_on_roster():
    result = {"2330": ["eps_growth"], "2867": ["foreign_net_buy"], "AAPL": ["has_futures"]}
    assert g.drop_delisted(result, {"2330", "AAPL"}) == ["2867"]
    assert sorted(result) == ["2330", "AAPL"]
