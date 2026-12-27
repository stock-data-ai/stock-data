"""款1 2026-12-18 新制：只對資料日 >= 施行日生效，舊資料仍走舊制。"""
from finance_tools.disposition import p1_reconcile as p


def _series(closes):
    return [(str(i), {"X": {"close": v}}) for i, v in enumerate(closes)]


def test_old_rule_before_effective_date():
    for mkt, std1 in (("TWSE", 32.0), ("TPEx", 30.0)):
        t = p.k1_cfg(mkt, "20261217")
        assert t["std1"] == std1 and t["diff"] == 20.0 and t["std2"] is not None


def test_new_rule_from_effective_date():
    for mkt in ("TWSE", "TPEx"):
        t = p.k1_cfg(mkt, "20261218")
        assert t["std1"] == 35.0 and t["diff"] == 30.0
        assert t["std2"] is None and t["gap"] is None
        assert t["pre"] == 25.0


def test_low_route_removed():
    old, new = p.k1_cfg("TWSE", "20261217"), p.k1_cfg("TWSE", "20261218")
    assert p._k1_base_ok(old, 26.0, 60.0)               # 舊制：25%＋價差 50 元
    assert not p._k1_base_ok(new, 26.0, 60.0)
    assert not p._k1_base_ok(new, 34.9, None)
    assert p._k1_base_ok(new, 35.1, None)


def test_trigger_uses_new_threshold():
    s = _series([100, 105, 110, 115, 120, 125])         # 已知 5 日累積約 22.8%
    old = p._trigger(s, "X", 125, p.k1_cfg("TWSE", "20261217"), 5.0, None, False)
    assert old["threshold"] == 32.0
    new = p._trigger(s, "X", 125, p.k1_cfg("TWSE", "20261218"), 5.0, None, False)
    assert new is None                                  # 要 35%（大盤 5%+30%），一天漲停也到不了


def test_tpex_other_clauses_aligned_with_twse_only_from_effective_date():
    old, new, twse = p.market_cfg("TPEx", "20261217"), p.market_cfg("TPEx", "20261218"), p.CFG["TWSE"]
    assert (old["pe_hi"], old["k4_turn"], old["k4_spread"], old["k1"]["pre"]) == (65.0, 5.0, 0.0, 27.0)
    for key in ("pe_hi", "k4_turn", "k4_spread"):
        assert new[key] == twse[key]
    assert new["k1"]["pre"] == twse["k1"]["pre"]
    assert new["k2"] == old["k2"] and new["k2_low"] == old["k2_low"]      # 款2 沒有改
    assert p.market_cfg("TWSE", "20261218") is twse
