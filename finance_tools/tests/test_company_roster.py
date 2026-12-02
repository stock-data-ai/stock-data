"""公司名冊（domains/company_roster）：CSV 解析與殘缺判斷。全部離線。"""
import pytest

from finance_tools.domains.company_roster import fetcher

HEADER = "出表日期,公司代號,公司名稱,公司簡稱,產業別,英文簡稱,住址\n"


def test_parse_strips_bom_and_code_and_keeps_quoted_commas():
    raw = ("﻿" + HEADER + '1151201, 2330 ,台灣積體電路製造股份有限公司,台積電,24,TSMC,"新竹市, 力行六路8號"\n').encode("utf-8")
    rows = fetcher.parse(raw)
    assert rows[0]["公司代號"] == "2330"
    assert rows[0]["英文簡稱"] == "TSMC"
    assert rows[0]["住址"] == "新竹市, 力行六路8號"


def test_parse_rejects_unexpected_layout():
    with pytest.raises(ValueError):
        fetcher.parse("代號,名稱\n2330,台積電\n".encode("utf-8"))
    with pytest.raises(ValueError):
        fetcher.parse(HEADER.encode("utf-8"))


def test_fetch_raw_rejects_truncated_response(monkeypatch):
    few = (HEADER + "".join(f"1151201,{1000 + i},x,x,01,X,x\n" for i in range(10))).encode("utf-8")
    monkeypatch.setattr(fetcher, "get_bytes", lambda *a, **k: few)
    monkeypatch.setattr(fetcher.time, "sleep", lambda s: None)
    with pytest.raises(ValueError, match="疑似殘缺"):
        fetcher.fetch_raw("listed")


def test_sources_order_is_board_priority():
    # 轉板當週兩板都列著，stock_map 取前面那板
    assert [b for b, _ in fetcher.SOURCES] == ["listed", "otc", "emerging"]
