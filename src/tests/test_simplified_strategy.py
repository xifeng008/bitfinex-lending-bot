"""2027-01-02 精简策略:模式 A 单阶段扫描,模式 B 起挂减 0.001%。"""
import copy
import json
import time

import pytest

from conftest import assert_scattered
from lending.bot import load_config, run_currency
from lending.pricing import BELOW_FLOOR_FILL_PATH, mode_a_scan, mode_a_target, mode_b_start_rate, wall_front_rate
from test_wall_sniper import FakeClient, _clean, _offer, _row  # noqa: F401

with open("config.json", encoding="utf-8") as f:
    CFG = json.load(f)["currencies"]

currencies = pytest.mark.parametrize("currency", ["USD", "UST"])
LEGACY = {
    "wall_direct_front_min_amount": 1_000_000,
    "wall_confirm_amount": 250_000,
    "wall_target_min_amount": 50_000,
    "wall_stage2_max_rate_pct": 0.045,
    "wall_vacuum_max_amount": 20_000,
    "mode_b_depth_undercut_pct": 0.0,
}


def cfg_of(currency, **over):
    return {**CFG[currency], **over}


def place(currency, book, cfg=None):
    c = FakeClient(book=book, available=1500)
    run_currency(c, currency, dict(cfg if cfg is not None else CFG[currency]), dry_run=False, verbose=False)
    return c


def rates(c):
    return [round(float(o["rate"]) * 100, 7) for o in c.submitted]


def check_scatter_and_period(c, center):
    rs = rates(c)
    assert_scattered(rs, center)
    for o, r in zip(c.submitted, rs):
        assert int(o["period"]) == (120 if r >= 0.030 - 1e-9 else 2)


@currencies
@pytest.mark.parametrize("low", [
    [(0.020, 400_000), (0.025, 400_000)],
    [(0.020, 1_500_000), (0.025999, 1_500_000)],
    [(0.025, 1_500_000)],
])
def test_below_floor_asks_excluded_from_cumulative(currency, low):
    cfg = cfg_of(currency)
    low_book = [_row(r, a) for r, a in low]
    for extra in ([], [_row(0.026, 100_000)], [_row(0.026, 300_000), _row(0.030, 299_999)]):
        scan = mode_a_scan(low_book + extra, cfg)
        assert scan["target_rate"] is None
        assert scan["base_cum_amount"] == pytest.approx(sum(r[3] for r in extra))
    scan = mode_a_scan(low_book + [_row(0.026, 300_000), _row(0.029, 299_999), _row(0.030, 1)], cfg)
    assert scan["target_rate"] == pytest.approx(0.030)
    assert scan["cum_at_target"] == pytest.approx(600_000)


@currencies
def test_below_floor_cumulative_only_uses_mode_b(currency, capsys):
    c = place(currency, [_row(0.020, 400_000), _row(0.025, 400_000), _row(0.028, 100_000)])
    assert "全部按模式 B" in capsys.readouterr().out
    check_scatter_and_period(c, 0.034)


@currencies
@pytest.mark.parametrize("wall", [0.020, 0.022, 0.025])
def test_large_below_floor_wall_still_front_runs(currency, wall):
    cfg = cfg_of(currency)
    book = [_row(0.018, 800_000), _row(wall, 800_000, 2), _row(wall + 0.0005, 700_001, 120),
            _row(0.030, 900_000)]
    scan = mode_a_scan(book, cfg)
    assert scan["path"] == BELOW_FLOOR_FILL_PATH
    assert scan["target_rate"] == pytest.approx(wall)
    assert wall_front_rate(wall, cfg, from_p3=True, allow_below_floor=True) == pytest.approx(wall - 0.0015)
    c = place(currency, book)
    assert rates(c) and all(r == pytest.approx(wall - 0.001) for r in rates(c))
    assert all(int(o["period"]) == 2 for o in c.submitted)


@currencies
@pytest.mark.parametrize("wall", [0.026, 0.027, 0.028, 0.029, 0.030, 0.031])
@pytest.mark.parametrize("amount", [500_000, 599_999])
def test_single_bucket_500k_front_runs_directly(currency, wall, amount, capsys):
    cfg = cfg_of(currency)
    book = [_row(wall, amount), _row(0.032, 2_000_000)]
    scan = mode_a_scan(book, cfg)
    assert scan["path"] == "direct" and scan["base_trigger"] == "single"
    assert scan["target_rate"] == pytest.approx(wall)
    c = place(currency, book)
    assert "模式 A 生效" in capsys.readouterr().out
    front = round(max(wall - 0.001, 0.026), 6)
    if front >= 0.0265:
        check_scatter_and_period(c, front)
    else:
        assert rates(c) and all(r == pytest.approx(0.026) for r in rates(c))
        assert all(int(o["period"]) == 2 for o in c.submitted)
    assert wall_front_rate(wall, cfg, from_p3=True) == pytest.approx(max(wall - 0.0015, 0.026))
    assert mode_a_scan([_row(wall, 499_999)], cfg)["target_rate"] is None


@currencies
@pytest.mark.parametrize("last", [200_000, 200_001, 450_000])
def test_cumulative_from_floor_600k_front_runs_directly(currency, last):
    cfg = cfg_of(currency)
    book = [_row(0.029, 480_000), _row(0.028, last), _row(0.027, 200_000),
            _row(0.026, 200_000), _row(0.025, 1_000_000), _row(0.0265, -5_000_000)]
    scan = mode_a_scan(book, cfg)
    assert scan["path"] == "direct" and scan["base_trigger"] == "cum"
    assert scan["target_rate"] == pytest.approx(0.028)
    assert scan["cum_at_target"] == pytest.approx(400_000 + last)
    check_scatter_and_period(place(currency, book), 0.027)
    assert mode_a_target([_row(0.026, 200_000), _row(0.027, 200_000), _row(0.028, 199_999)], cfg) is None


@currencies
@pytest.mark.parametrize("cumulative", [False, True])
def test_cap_0031_included_0032_falls_back(currency, cumulative, capsys):
    prefix = [_row(0.030, 300_000)] if cumulative else []
    amount = 300_000 if cumulative else 500_000
    inside = place(currency, prefix + [_row(0.031, amount)])
    assert "模式 A 生效" in capsys.readouterr().out
    check_scatter_and_period(inside, 0.030)
    assert all(int(o["period"]) == 120 for o in inside.submitted)

    outside_book = prefix + [_row(0.032, amount)]
    assert mode_a_target(outside_book, cfg_of(currency)) is None
    outside = place(currency, outside_book)
    assert "全部按模式 B" in capsys.readouterr().out
    check_scatter_and_period(outside, 0.034)


@currencies
@pytest.mark.parametrize("depth,expected", [
    (None, 0.034),
    (0.010, 0.034),
    (0.034, 0.034),
    (0.035, 0.034),
    (0.0355, 0.0345),
    (0.040, 0.039),
    (0.0499, 0.0489),
    (0.050, 0.049),
    (0.060, 0.049),
])
def test_mode_b_subtracts_undercut_from_start(currency, depth, expected):
    cfg = cfg_of(currency)
    assert mode_b_start_rate(depth, cfg) == pytest.approx(expected, abs=1e-12)
    if depth in (0.0355, 0.040, 0.0499, 0.050, 0.060):
        check_scatter_and_period(place(currency, [_row(depth, 350_000)]), expected)
    elif depth == 0.035:
        book = [_row(0.033, 100_000), _row(0.035, 250_000)]
        check_scatter_and_period(place(currency, book), expected)


@currencies
def test_mode_b_start_never_below_floor(currency):
    cfg = cfg_of(currency, mode_b_low_depth_start_pct=0.0265)
    assert mode_b_start_rate(None, cfg) == pytest.approx(0.026)
    assert mode_b_start_rate(0.020, cfg) == pytest.approx(0.026)
    cfg = cfg_of(currency, fallback_start_undercut_pct=0.020)
    for depth in (None, 0.040, 0.060):
        assert mode_b_start_rate(depth, cfg) == pytest.approx(0.030 if depth == 0.060 else 0.026)
    c = place(currency, [_row(0.040, 350_000)], cfg)
    assert rates(c) and all(r == pytest.approx(0.026) for r in rates(c))


@currencies
def test_existing_mode_b_offer_steps_only_by_regular_amount(currency):
    now = time.time() * 1000
    c = FakeClient(offers=[_offer(1, 0.034, 31, now, period=120)], book=[_row(0.035, 700_000)])
    run_currency(c, currency, cfg_of(currency), dry_run=False, verbose=False)
    assert [float(o[14]) * 100 for o in c.offers] == [pytest.approx(0.0332)]


@currencies
@pytest.mark.parametrize("age,replace", [(9, False), (11, True)])
def test_mode_a_takes_over_mode_b_after_ten_minutes(currency, age, replace):
    now = time.time() * 1000
    c = FakeClient(offers=[_offer(1, 0.034, age, now, period=120)], book=[_row(0.031, 500_000)])
    run_currency(c, currency, cfg_of(currency), dry_run=False, verbose=False)
    if replace:
        assert c.cancelled == [1]
        check_scatter_and_period(c, 0.030)
    else:
        assert c.cancelled == [] and c.submitted == []


@currencies
def test_legacy_config_keys_are_ignored_on_load_and_run(currency, tmp_path, monkeypatch):
    legacy = cfg_of(currency, **LEGACY, unknown_extra_key="ignored")
    original = copy.deepcopy(legacy)
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"currencies": {currency: legacy}}), encoding="utf-8")
    monkeypatch.setenv("CONFIG_PATH", str(path))
    loaded = load_config()["currencies"][currency]
    for key in LEGACY:
        assert key not in loaded

    books = [
        [_row(0.030, 550_000), _row(0.031, 100_000)],
        [_row(0.020, 800_000), _row(0.026, 50_000)],
        [_row(0.035, 900_000)],
    ]
    for b in books:
        assert mode_a_scan(b, legacy) == mode_a_scan(b, cfg_of(currency))
    for d in (None, 0.030, 0.040, 0.060):
        assert mode_b_start_rate(d, legacy) == mode_b_start_rate(d, cfg_of(currency))
    check_scatter_and_period(place(currency, books[0], legacy), 0.029)
    check_scatter_and_period(place(currency, books[2], loaded), 0.034)
    assert legacy == original


@currencies
def test_legacy_cap_alias_and_new_cap_precedence(currency, tmp_path, monkeypatch):
    old = cfg_of(currency, **LEGACY, wall_stage1_max_rate_pct=0.029)
    old.pop("wall_max_rate_pct")
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"currencies": {currency: old}}), encoding="utf-8")
    monkeypatch.setenv("CONFIG_PATH", str(path))
    loaded = load_config()["currencies"][currency]
    assert loaded["wall_max_rate_pct"] == 0.029
    assert "wall_stage1_max_rate_pct" not in loaded
    assert mode_a_scan([_row(0.030, 500_000)], loaded)["target_rate"] is None
    both = {**old, "wall_max_rate_pct": 0.031}
    assert mode_a_scan([_row(0.030, 500_000)], both)["target_rate"] == pytest.approx(0.030)


@currencies
def test_active_config_contains_only_simplified_fields(currency):
    cfg = CFG[currency]
    assert not set(LEGACY).intersection(cfg)
    assert cfg["wall_max_rate_pct"] == 0.031
    assert cfg["fallback_start_undercut_pct"] == 0.001
    assert cfg["min_offer_size"] == 150 and cfg["max_offer_size"] == 1500
    assert cfg["min_dust_consolidate_size"] == 5.0 and cfg["sniper_pct"] == 0
    assert cfg["recall_unused_loans"] is False
