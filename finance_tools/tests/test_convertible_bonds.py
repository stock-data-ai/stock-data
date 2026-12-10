import pytest

from finance_tools.domains.convertible_bonds.tasks import MIN_ROWS, build


def row(cb_id, **kw):
    base = {
        "cb_id": cb_id, "cb_name": "測試一 ", "date": "2026-12-09",
        "InitialDateOfConversion": "2025-03-11", "DueDateOfConversion": "2029-12-10",
        "InitialDateOfStopConversion": "", "DueDateOfStopConversion": "",
        "ConversionPrice": 34.0, "LatestInitialDateOfPut": "", "LatestDueDateOfPut": "", "LatestPutPrice": 100.0,
        "InitialDateOfEarlyRedemption": "", "DueDateOfEarlyRedemption": "", "EarlyRedemptionPrice": 0.0,
        "DateOfDelisted": "", "IssuanceAmount": 800000000.0, "OutstandingAmount": 799900032.0,
        "ReferencePrice": 102.7, "PriceOfUnderlyingStock": 24.4, "CouponRate": 0.0,
    }
    base.update(kw)
    return base


def filler():
    return [row(f"9{i:04d}") for i in range(MIN_ROWS)]


def test_groups_by_stock_code_and_rounds_amounts():
    out = build(filler() + [row("11011"), row("140201"), row("140202")], "now")
    assert [b["id"] for b in out["bonds"]["1402"]] == ["140201", "140202"]
    b = out["bonds"]["1101"][0]
    assert b["outstanding"] == 799_900_000 and b["issued"] == 800_000_000
    assert b["name"] == "測試一"
    # 空日期、沒有賣回期間的 100 元都不寫
    assert "stopStart" not in b and "putPrice" not in b and "callPrice" not in b


def test_drops_fully_converted_and_already_delisted():
    out = build(filler() + [
        row("11011", OutstandingAmount=0),
        row("11012", DateOfDelisted="2026-12-08"),
        row("11013", DateOfDelisted="2026-12-21"),  # 預定下櫃，還沒到
    ], "now")
    assert [b["id"] for b in out["bonds"]["1101"]] == ["11013"]
    assert out["bonds"]["1101"][0]["delist"] == "2026-12-21"


def test_keeps_put_price_when_put_period_exists():
    out = build(filler() + [row("13166", LatestInitialDateOfPut="2026-11-17", LatestDueDateOfPut="2026-12-27",
                                LatestPutPrice=100.5)], "now")
    assert out["bonds"]["1316"][0]["putPrice"] == 100.5


def test_rejects_incomplete_day():
    with pytest.raises(ValueError):
        build([row("11011")], "now")
