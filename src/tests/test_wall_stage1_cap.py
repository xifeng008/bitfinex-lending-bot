"""模式 A 单阶段扫描上限 0.031%(含)。"""
import json

import pytest

from conftest import assert_scattered
from lending.bot import run_currency
from lending.pricing import (
    DEFAULT_WALL_MAX_RATE_PCT,
    ask_depth_rate_from_book,
    mode_a_scan,
    mode_a_target,
    wall_front_rate,
)
from test_wall_cumulative import FakeClient, book, cfg_of, clean  # noqa: F401

currencies = pytest.mark.parametrize("currency", ["USD", "UST"])


def test_both_currency_configs_declare_single_cap():
    with open("config.json", encoding="utf-8") as f:
        cfg = json.load(f)["currencies"]
    assert DEFAULT_WALL_MAX_RATE_PCT == 0.031
    for currency in ("USD", "UST"):
        assert cfg[currency]["wall_max_rate_pct"] == 0.031
        assert "wall_stage1_max_rate_pct" not in cfg[currency]
        assert "wall_stage2_max_rate_pct" not in cfg[currency]


@currencies
@pytest.mark.parametrize("rate", [0.031, 0.031999])
@pytest.mark.parametrize("levels_kind", ["single", "cumulative"])
def test_at_0031_inclusive_directly_front_runs(currency, rate, levels_kind):
    cfg = cfg_of(currency)
    b = book((rate, 500_000)) if levels_kind == "single" else book((0.029, 300_000), (rate, 300_000))
    scan = mode_a_scan(b, cfg)
    assert scan["cap_bucket"] == 31
    assert scan["base_bucket"] == 31
    assert scan["path"] == "direct"
    assert scan["target_rate"] == pytest.approx(0.031)
    assert wall_front_rate(scan["target_rate"], cfg) == pytest.approx(0.030)


@currencies
@pytest.mark.parametrize("base", [0.025, 0.030, 0.031, 0.031999])
@pytest.mark.parametrize("target", [0.038, 0.045, 0.046])
def test_no_second_stage_above_cap(currency, base, target):
    cfg = cfg_of(currency)
    scan = mode_a_scan(book((base, 500_000), (target, 900_000)), cfg)
    if base == 0.025:
        assert scan["target_rate"] is None and scan["path"] is None
    else:
        assert scan["path"] == "direct"
        assert scan["target_rate"] == pytest.approx(0.030 if base == 0.030 else 0.031)


ABOVE = [
    [(0.032, 1_000_000)],
    [(0.032, 2_000_000)],
    [(0.032, 500_000)],
    [(0.032, 600_000)],
    [(0.028, 300_000), (0.032, 300_000)],
    [(0.032, 300_000), (0.0329, 300_000)],
    [(0.035, 1_000_000)],
    [(0.045, 1_200_000)],
]


@currencies
@pytest.mark.parametrize("levels", ABOVE)
def test_above_0031_falls_back_to_mode_b(currency, levels, capsys):
    cfg = cfg_of(currency)
    b = book(*levels)
    scan = mode_a_scan(b, cfg)
    assert scan["target_rate"] is None and scan["path"] is None
    assert "0.031% 上限" in scan["reason"]
    assert mode_a_target(b, cfg) is None

    c = FakeClient(book=b, available=1000)
    run_currency(c, currency, cfg, dry_run=False, verbose=False)
    out = capsys.readouterr().out
    assert "全部按模式 B" in out
    assert "模式 A 生效" not in out
    depth = ask_depth_rate_from_book(b, cfg["ask_depth_target"])
    expected = (min(depth, 0.050) if depth > 0.035 else 0.035) - 0.001
    assert_scattered([float(o["rate"]) * 100 for o in c.submitted], expected)


@currencies
@pytest.mark.parametrize("missing", ["absent", None, ""])
def test_cap_default_when_missing(currency, missing):
    cfg = cfg_of(currency)
    if missing == "absent":
        cfg.pop("wall_max_rate_pct")
    else:
        cfg["wall_max_rate_pct"] = missing
    assert mode_a_scan(book((0.031, 1_000_000)), cfg)["target_rate"] == pytest.approx(0.031)
    assert mode_a_scan(book((0.032, 1_000_000)), cfg)["target_rate"] is None


@currencies
def test_cap_is_configurable(currency):
    cfg = cfg_of(currency, wall_max_rate_pct=0.030)
    assert mode_a_scan(book((0.030, 500_000)), cfg)["target_rate"] == pytest.approx(0.030)
    scan = mode_a_scan(book((0.031, 1_000_000)), cfg)
    assert scan["cap_bucket"] == 30 and scan["target_rate"] is None
    legacy = cfg_of(currency, wall_stage1_max_rate_pct=0.029)
    legacy.pop("wall_max_rate_pct")
    assert mode_a_scan(book((0.030, 500_000)), legacy)["target_rate"] is None
