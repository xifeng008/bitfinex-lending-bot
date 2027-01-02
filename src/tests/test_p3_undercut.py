"""模式 A 墙前减价:P2 减 0.001%/日,P3 减 0.0015%/日;分散宽度不变。"""
import json

import pytest

from conftest import assert_scattered
from lending.bot import run_currency
from lending.pricing import LADDER_OFFSET_PCT, mode_b_start_rate, wall_front_rate
from test_wall_sniper import FakeClient, _clean, _rates, _row, _truncated_p2_no_wall  # noqa: F401

with open("config.json", encoding="utf-8") as f:
    CFG = json.load(f)["currencies"]


@pytest.mark.parametrize("currency", ["USD", "UST"])
@pytest.mark.parametrize("source,undercut", [("P2", 0.001), ("P3", 0.0015)])
@pytest.mark.parametrize("wall,amount,below", [
    (0.030, 500_000, False),
    (0.020, 1_500_001, True),
    (0.025, 2_000_000, True),
])
def test_explicit_p2_and_p3_undercuts(currency, source, undercut, wall, amount, below):
    cfg = dict(CFG[currency])
    wall_book = [_row(wall, amount)]
    expected = round(wall - undercut, 6)
    assert cfg["wall_undercut_pct"] == 0.001
    assert cfg["wall_p3_compensation_pct"] == 0.0005
    assert LADDER_OFFSET_PCT == 0.001
    assert wall_front_rate(wall, cfg, from_p3=source == "P3", allow_below_floor=below) == pytest.approx(expected, abs=1e-12)

    defaults = dict(cfg)
    defaults.pop("wall_p3_compensation_pct")
    assert wall_front_rate(wall, defaults, from_p3=source == "P3", allow_below_floor=below) == pytest.approx(expected, abs=1e-12)

    c = FakeClient(book=wall_book if source == "P2" else _truncated_p2_no_wall(), available=1500)
    c.book_p3 = wall_book
    run_currency(c, currency, cfg, dry_run=False, verbose=False)
    assert (f"book/f{currency}/P3?len=250" in c.book_paths) == (source == "P3")
    rates = _rates(c)
    if below:
        assert rates and all(r == pytest.approx(expected, abs=1e-7) for r in rates)
        assert all(int(o["period"]) == 2 for o in c.submitted)
    else:
        assert_scattered(rates, expected)
        assert all(int(o["period"]) == (120 if r >= 0.030 - 1e-9 else 2) for o, r in zip(c.submitted, rates))


@pytest.mark.parametrize("currency", ["USD", "UST"])
def test_p3_normal_wall_floor_and_mode_b_unchanged(currency):
    cfg = dict(CFG[currency])
    for wall in (0.026, 0.027):
        assert wall_front_rate(wall, cfg, from_p3=True) == pytest.approx(0.026)
    assert wall_front_rate(0.0275, cfg, from_p3=True) == pytest.approx(0.026)
    assert mode_b_start_rate(0.040, cfg) == pytest.approx(0.039)
