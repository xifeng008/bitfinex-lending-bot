"""USD、UST 两档天期:< 0.030%/日 → 2 天;>= 0.030%/日 → 120 天。"""
import json
from pathlib import Path

import pytest

from lending.pricing import period_for_rate, pick_period

CONFIG = json.loads((Path(__file__).resolve().parents[2] / "config.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("currency", ["USD", "UST"])
@pytest.mark.parametrize("rate,days", [
    (0.020, 2),
    (0.022, 2),
    (0.026, 2),
    (0.029, 2),
    (0.029999, 2),
    (0.030, 120),
    (0.0003 * 100, 120),
    (0.030001, 120),
    (0.035, 120),
    (0.046, 120),
])
def test_configured_offer_period_tiers(currency, rate, days):
    cfg = CONFIG["currencies"][currency]
    assert cfg["max_period_days"] == 120
    assert period_for_rate(rate) == days
    assert pick_period(rate, 30, 0.0, cfg) == days


@pytest.mark.parametrize("currency", ["USD", "UST"])
@pytest.mark.parametrize("cap,short,long", [
    (2, 2, 2),
    (7, 2, 7),
    (30, 2, 30),
    (120, 2, 120),
    (240, 2, 120),
])
def test_offer_period_respects_max_period_days(currency, cap, short, long):
    cfg = dict(CONFIG["currencies"][currency], max_period_days=cap)
    assert pick_period(0.029999, 30, 0.0, cfg) == short
    for rate in (0.030, 0.035, 0.046):
        assert pick_period(rate, 30, 0.0, cfg) == long
        assert pick_period(rate, 30, 0.0, {}) == 120
