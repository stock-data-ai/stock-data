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


def test_seen_dates_only_against_previous_file():
    rows = filler() + [row("11011"), row("11012", InitialDateOfEarlyRedemption="2026-12-20", DueDateOfEarlyRedemption="2027-01-20")]
    # 沒有上一份：全部當基準
    first = build(rows, "2026-12-10T19:00:00+08:00")
    assert all("listedSeen" not in b and "callSeen" not in b for items in first["bonds"].values() for b in items)
    # 新掛牌、新出現的提前贖回
    prev = build(filler() + [row("11012")], "2026-12-09T19:00:00+08:00", prev={"bonds": {}})
    prev_no_seen = {"bonds": {c: [{k: v for k, v in b.items() if not k.endswith("Seen")} for b in items]
                              for c, items in prev["bonds"].items()}}
    out = build(rows, "2026-12-10T19:00:00+08:00", prev=prev_no_seen)
    b1, b2 = out["bonds"]["1101"]
    assert b1["listedSeen"] == "2026-12-10" and "callSeen" not in b1
    assert "listedSeen" not in b2 and b2["callSeen"] == "2026-12-10"
    # 隔天照帶；超過保留天數丟掉
    nxt = build(rows, "2026-12-11T09:00:00+08:00", prev=out)
    assert nxt["bonds"]["1101"][1]["callSeen"] == "2026-12-10"
    late = build(rows, "2026-12-30T09:00:00+08:00", prev=out)
    assert "callSeen" not in late["bonds"]["1101"][1] and "listedSeen" not in late["bonds"]["1101"][0]


def test_stale_only_when_older_than_previous_trading_day():
    from datetime import date
    from finance_tools.domains.convertible_bonds.tasks import stale
    # 2026-12-11（五）：前一交易日 12-10
    assert not stale("2026-12-10", date(2026, 12, 11))
    assert stale("2026-12-09", date(2026, 12, 11))
    # 週一早上拿到週五的不算停更
    assert not stale("2026-12-11", date(2026, 12, 14))


def test_roster_names_and_shares(tmp_path):
    from finance_tools.domains.convertible_bonds.tasks import load_roster
    (tmp_path / "listed.csv").write_text(
        '﻿出表日期,公司代號,公司名稱,公司簡稱,已發行普通股數或TDR原股發行股數\n"1151209","1101","臺灣水泥","台泥","7723181742"\n',
        encoding="utf-8")
    (tmp_path / "otc.csv").write_text(
        '﻿出表日期,公司代號,公司名稱,公司簡稱,已發行普通股數或TDR原股發行\n"1151209","1240","茂生農經","茂生農經",""\n',
        encoding="utf-8")
    roster = load_roster(tmp_path)
    assert roster == {"1101": {"name": "台泥", "shares": 7723181742}, "1240": {"name": "茂生農經"}}
    out = build(filler() + [row("11011")], "now", roster=roster)
    assert out["companies"] == {"1101": {"name": "台泥", "shares": 7723181742}}
