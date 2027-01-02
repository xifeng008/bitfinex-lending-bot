"""模式 A:第一阶段基础墙上限 0.031%,第二阶段仍可扫到 0.045%。"""
import json

import pytest

from conftest import assert_scattered
from lending.bot import run_currency
from lending.pricing import (
    DEFAULT_WALL_STAGE1_MAX_RATE_PCT,
    mode_a_scan,
    mode_a_target,
    wall_front_rate,
)
from test_wall_cumulative import FakeClient, book, cfg_of, clean  # noqa: F401

currencies = pytest.mark.parametrize("currency", ["USD", "UST"])


def test_both_currency_configs_declare_independent_caps():
    with open("config.json", encoding="utf-8") as f:
        cfg = json.load(f)["currencies"]
    assert DEFAULT_WALL_STAGE1_MAX_RATE_PCT == 0.031
    for currency in ("USD", "UST"):
        assert cfg[currency]["wall_stage1_max_rate_pct"] == 0.031
        assert cfg[currency]["wall_stage2_max_rate_pct"] == 0.045


@currencies
@pytest.mark.parametrize("rate", [0.031, 0.031999])
@pytest.mark.parametrize("levels_kind", ["single", "cumulative"])
def test_stage1_at_0031_inclusive_directly_front_runs(currency, rate, levels_kind):
    cfg = cfg_of(currency)
    b = book((rate, 1_000_000)) if levels_kind == "single" else book((0.029, 300_000), (rate, 300_000))
    scan = mode_a_scan(b, cfg)
    assert scan["stage1_cap_bucket"] == 31
    assert scan["cap_bucket"] == 45
    assert scan["base_bucket"] == 31
    assert scan["path"] == "direct"
    assert scan["target_rate"] == pytest.approx(0.031)
    assert wall_front_rate(scan["target_rate"], cfg) == pytest.approx(0.030)


@currencies
@pytest.mark.parametrize("base", [0.025, 0.030, 0.031, 0.031999])
@pytest.mark.parametrize("target", [0.038, 0.045, 0.045999])
def test_stage2_still_reaches_0045(currency, base, target):
    cfg = cfg_of(currency)
    scan = mode_a_scan(book((base, 500_000), (target, 50_000)), cfg)
    base_bucket = 31 if base == 0.031999 else round(base * 1000)
    assert scan["base_bucket"] == base_bucket
    assert scan["path"] == "normal"
    assert scan["start_bucket"] == max(base_bucket + 1, 26)
    assert scan["target_rate"] == pytest.approx(0.038 if target == 0.038 else 0.045)


@currencies
@pytest.mark.parametrize("base", [0.025, 0.031])
@pytest.mark.parametrize("target", [0.046, 0.050])
def test_stage2_above_0045_still_abandons_mode_a(currency, base, target):
    cfg = cfg_of(currency)
    b = book((base, 500_000), (target, 50_000))
    scan = mode_a_scan(b, cfg)
    assert scan["start_bucket"] == (26 if base == 0.025 else 32)
    assert scan["target_rate"] is None and scan["path"] is None
    assert "第二阶段扫到 0.045% 上限" in scan["reason"]
    assert mode_a_target(b, cfg) is None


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
def test_stage1_above_0031_falls_back_to_mode_b(currency, levels, capsys):
    cfg = cfg_of(currency)
    b = book(*levels)
    scan = mode_a_scan(b, cfg)
    base = scan["base_rate"]
    assert base >= 0.032
    assert scan["target_rate"] is None and scan["path"] is None
    assert scan["reason"] == f"第一阶段基础墙 {base:.3f}% 高于 0.031% 上限,放弃模式 A"
    assert mode_a_target(b, cfg) is None

    c = FakeClient(book=b, available=1000)
    run_currency(c, currency, cfg, dry_run=False, verbose=False)
    out = capsys.readouterr().out
    assert "全部按模式 B" in out
    assert "模式 A 生效" not in out
    expected = min(base if base > 0.035 else 0.035, 0.050)
    assert_scattered([float(o["rate"]) * 100 for o in c.submitted], expected)


@currencies
@pytest.mark.parametrize("missing", ["absent", None, ""])
def test_stage1_cap_default_when_missing(currency, missing):
    cfg = cfg_of(currency)
    if missing == "absent":
        cfg.pop("wall_stage1_max_rate_pct")
    else:
        cfg["wall_stage1_max_rate_pct"] = missing
    assert mode_a_scan(book((0.031, 1_000_000)), cfg)["target_rate"] == pytest.approx(0.031)
    assert mode_a_scan(book((0.032, 1_000_000)), cfg)["target_rate"] is None


@currencies
def test_stage1_and_stage2_caps_are_independently_configurable(currency):
    cfg = cfg_of(currency, wall_stage1_max_rate_pct=0.030, wall_stage2_max_rate_pct=0.040)
    assert mode_a_scan(book((0.030, 500_000), (0.040, 50_000)), cfg)["target_rate"] == pytest.approx(0.040)
    assert mode_a_scan(book((0.030, 500_000), (0.041, 50_000)), cfg)["target_rate"] is None
    scan = mode_a_scan(book((0.031, 1_000_000)), cfg)
    assert scan["stage1_cap_bucket"] == 30 and scan["cap_bucket"] == 40
    assert scan["target_rate"] is None
    assert scan["reason"] == "第一阶段基础墙 0.031% 高于 0.030% 上限,放弃模式 A"
