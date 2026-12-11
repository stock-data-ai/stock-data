"""投信官網持股欄位整理（etf_utils.parse_number／clean_holding_name／futures_holding）。

2026-12 被動式 ETF 從 CMoney 改抓各投信官網，十幾支爬蟲原本各寫一份數字解析、名稱整理與期貨列組法，
收成這三個共用入口。這裡鎖住會讓網站資料走樣的細節：缺值不是 0、外國股名不黏在一起、空單口數為負。
"""
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "etf_Crawler"))
_spec = importlib.util.spec_from_file_location("etf_utils", ROOT / "etf_Crawler" / "etf_utils.py")
u = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(u)


@pytest.mark.parametrize("raw,expected", [
    ("1,234", 1234.0),
    ("31.44%", 31.44),
    ("NT$ 18,320,000", 18320000.0),
    (2603, 2603.0),
    ("-97.61", -97.61),
    # 缺值不是 0
    ("", None),
    (None, None),
    ("-", None),
    ("N/A", None),
    (float("nan"), None),        # Excel 空格（復華）
    ("nan", None),
    ("inf", None),
])
def test_parse_number(raw, expected):
    assert u.parse_number(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    ("  台積電 ", "台積電"),
    ("國巨*", "國巨"),
    ("Avio  SpA", "Avio SpA"),        # 只合併空白，不整個刪掉
    ("C 8 1/8 07/15/39", "C 8 1/8 07/15/39"),
    (None, ""),
])
def test_clean_holding_name(raw, expected):
    assert u.clean_holding_name(raw) == expected


def test_futures_long():
    assert u.futures_holding("0050", "臺股期貨", 0.144, 448, "202612TX") == {
        "name": "臺股期貨", "weight": 0.14, "shares": 448, "foreignCode": "202612TX"}


@pytest.mark.parametrize("weight,contracts", [(-97.61, 39), (97.61, -39)])
def test_futures_short_either_sign(weight, contracts):
    """反向型：官網有的給負權重、有的給負口數，結果一律權重正、口數負。"""
    h = u.futures_holding("00651R", "恆生指數期貨", weight, contracts, "202612HSI")
    assert h["weight"] == 97.61 and h["shares"] == -39


@pytest.mark.parametrize("weight,contracts,code", [
    (0.004, 1, "202612TX"),    # 四捨五入後 0%
    (None, 1, "202612TX"),     # 缺權重
    (1.0, None, "202612TX"),   # 缺口數
    (1.0, 1, "TX"),            # 沒有年月
    (1.0, 1, "台指202612"),    # 官網改格式
])
def test_futures_rejected(weight, contracts, code):
    assert u.futures_holding("X", "期貨", weight, contracts, code) is None
