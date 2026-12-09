"""台股股利唯一入口（FinMind 單一來源，2026-12-09）。"""

from datetime import date

from finance_tools.domains.dividends import sync

ROWS = [
    {"year": "115年第2季", "CashEarningsDistribution": 7.00000137, "CashExDividendTradingDate": "2026-12-10",
     "CashDividendPaymentDate": "2027-01-07"},
    {"year": "115年第1季", "CashEarningsDistribution": 7.0, "CashExDividendTradingDate": "2026-09-16",
     "CashDividendPaymentDate": "2026-10-08"},
    {"year": "114年", "CashEarningsDistribution": 5.2, "StockEarningsDistribution": 0.5,
     "CashExDividendTradingDate": "2026-07-09", "CashDividendPaymentDate": "2026-08-07"},
    {"year": "114年前半年度", "CashEarningsDistribution": 1.0},
    {"year": "115年第3季", "CashEarningsDistribution": 0},
]


def test_parse_year():
    assert sync.parse_year("115年第2季") == (2026, "第2季", 2)
    assert sync.parse_year("114年") == (2025, "年度", 1)
    assert sync.parse_year("114年後半年度") == (2025, "下半年", 2)
    assert sync.parse_year("115") is None, "ETF 的 year 看不出期別"


def test_records_from_finmind():
    recs = sync.to_records(ROWS)
    assert [(r["year"], r["period"]) for r in recs] == [(2026, "第2季"), (2026, "第1季"), (2025, "年度"), (2025, "上半年")]
    assert recs[0] == {"year": 2026, "period": "第2季", "sequence": 2, "cashDividend": 7.0, "stockDividend": 0.0,
                       "totalDividend": 7.0, "exDividendDate": "2026-12-10", "payoutDate": "2027-01-07"}
    assert recs[2]["totalDividend"] == 5.7 and recs[3]["exDividendDate"] is None
    assert "exRightDate" in recs[2] and "exRightDate" not in recs[0], "有配股才有除權日"


def test_merge_finmind_wins_and_legacy_fields_go():
    existing = [
        {"year": 2026, "period": "第2季", "sequence": 2, "cashDividend": 7.0, "payoutDate": "2026-08-11", "status": "董事會決議"},
        {"year": 2026, "period": "第3季", "sequence": 3, "cashDividend": 9.0, "payoutDate": "2026-11-10",
         "status": "董事會決議", "periodRange": "x", "boardDate": "2026-11-10"},
        {"year": 2020, "period": "年度", "sequence": 1, "cashDividend": 10.0, "exDividendDate": "2020-07-01", "payoutDate": "2020-08-01"},
    ]
    merged = sync.merge_records(existing, sync.to_records(ROWS[:1]))
    assert merged[0]["year"] == 2026 and merged[0]["sequence"] == 3
    assert "payoutDate" not in merged[0] and "status" not in merged[0] and "boardDate" not in merged[0], \
        "舊 MOPS 紀錄的 payoutDate 是決議日，拿掉"
    assert merged[1]["payoutDate"] == "2027-01-07", "同一期以 FinMind 為準"
    assert merged[2]["payoutDate"] == "2020-08-01", "舊的真發放日不動"
    assert sync.frequency_from_records(merged) == "季"


def test_etf_items_and_frequency():
    rows = [{"year": "115", "CashEarningsDistribution": c, "CashExDividendTradingDate": d, "CashDividendPaymentDate": p}
            for c, d, p in [(1.25, "2026-11-17", "2026-12-11"), (1.01, "2026-08-18", "2026-09-11"),
                            (0.66, "2026-05-19", "2026-06-12"), (0.42, "2026-02-26", "2026-03-23")]]
    items = sync.etf_items(rows)
    assert items[0] == {"label": "2026-11", "cash": 1.25, "ex": "2026-11-17", "pay": "2026-12-11"}
    assert sync.etf_frequency(items, date(2026, 12, 9)) == "季"


def test_stock_items_last_two_years():
    items = sync.stock_items(sync.to_records(ROWS), 2025)
    assert [i["label"] for i in items] == ["2026Q2", "2026Q1", "2025", "2025H1"]
    assert items[2] == {"label": "2025", "cash": 5.2, "stock": 0.5, "ex": "2026-07-09", "pay": "2026-08-07"}, \
        "這列 FinMind 沒給除權日，不寫 exr"


def test_cash_and_stock_rows_of_the_same_period_are_merged():
    """富邦金 113 年：現金與股票股利分兩列（除息、除權日不同），不能讓後一列蓋掉現金。"""
    rows = [{"year": "113年", "CashEarningsDistribution": 4.25, "CashExDividendTradingDate": "2025-07-01",
             "CashDividendPaymentDate": "2025-07-31"},
            {"year": "113年", "StockStatutorySurplus": 0.25, "StockExDividendTradingDate": "2025-09-25"}]
    [rec] = sync.to_records(rows)
    assert rec["cashDividend"] == 4.25 and rec["stockDividend"] == 0.25 and rec["totalDividend"] == 4.5
    assert rec["exDividendDate"] == "2025-07-01" and rec["payoutDate"] == "2025-07-31", "除息、發放日用現金那列"
    assert rec["exRightDate"] == "2025-09-25", "除權日用股票那列"
    fix = [{"year": "114年", "CashEarningsDistribution": 4.0}, {"year": "114年", "CashEarningsDistribution": 4.25}]
    assert sync.to_records(fix)[0]["cashDividend"] == 4.25, "兩列都有現金是更正，取後面那列"
