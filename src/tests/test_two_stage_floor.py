"""2026-12-30 两段式保底:0.026% 挂满 180 分钟降到 0.025%,之后每 60 分钟降 0.001%,最低 0.022%;防回弹。"""
from __future__ import annotations
from conftest import assert_scattered

import json
import time

import pytest

from lending import bot
from lending.bot import run_currency
from lending.pricing import floor_break_next_rate, hard_floor_pct, period_for_rate
from test_wall_sniper import FakeClient, _offer, _row, USD_THICK

CFG = json.loads(open("config.json", encoding="utf-8").read())["currencies"]
USD = dict(CFG["USD"])
UST = dict(CFG["UST"])

# 模式 A,墙前价 = 0.026%(目标墙桶 0.027)
WALL_AT_FLOOR = [_row(0.0140, 1_000_000), _row(0.0270, 900_000)]
# 模式 B(无目标墙)
NO_WALL = [_row(0.0250, 60_000), _row(0.0280, 300_000), _row(0.0330, 200_000)]
# 模式 A,墙前价 0.027% > 0.026%(USD_THICK 目标墙桶 0.028)
WALL_RECOVERED = USD_THICK


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(bot.time, "sleep", lambda *_: None)
    for t in (bot.OFFER_BORN, bot.OFFER_MARKET, bot.OFFER_START_RATE, bot.OFFER_IDLE_SINCE,
              bot.OFFER_AT_FLOOR_SINCE, bot.OFFER_CENTER):
        t.clear()
    bot.DEAD_WALL_FRONT.clear()
    bot.LADDER_MIGRATED.clear()
    yield


def _live(c):
    return sorted(round(float(o[14]) * 100, 7) for o in c.offers)


def _run(rate, age, book, currency="USD", cfg=None, period=2, amount=1000.0, restart=False):
    now = time.time() * 1000
    c = FakeClient(offers=[_offer(1, rate, age, now, period=period, amount=amount)], book=book, available=0.0)
    if not restart:
        bot.LADDER_MIGRATED.update({"USD", "UST"})
    run_currency(c, currency, dict(cfg or (USD if currency == "USD" else UST)), dry_run=False, verbose=False)
    return c


def test_config_two_stage_floor_keys():
    for c in (USD, UST):
        assert c["min_daily_rate_pct"] == 0.026
        assert c["mode_b_min_daily_rate_pct"] == 0.026
        assert c["absolute_min_daily_rate_pct"] == 0.022
        assert c["floor_hold_minutes"] == 180
        assert c["floor_step_pct"] == 0.001
        assert c["floor_step_minutes"] == 60
        assert c["max_offer_size"] == 1500 and c["min_offer_size"] == 150
        assert c["recall_unused_loans"] is False
        assert hard_floor_pct(c) == pytest.approx(0.022)


def test_helper_schedule():
    assert floor_break_next_rate(0.026, 179, USD) is None
    assert floor_break_next_rate(0.026, 180, USD) == pytest.approx(0.025)
    assert floor_break_next_rate(0.025, 59, USD) is None
    assert floor_break_next_rate(0.025, 60, USD) == pytest.approx(0.024)
    assert floor_break_next_rate(0.022, 600, USD) is None
    assert floor_break_next_rate(0.027, 600, USD) is None
    assert floor_break_next_rate(0.020, 600, USD) is None


@pytest.mark.parametrize("currency", ["USD", "UST"])
@pytest.mark.parametrize("book", [WALL_AT_FLOOR, NO_WALL])
@pytest.mark.parametrize("age", [30, 81, 120, 179])
def test_at_floor_under_180_stays(currency, book, age):
    c = _run(0.026, age, book, currency)
    assert c.cancelled == [] and _live(c) == [pytest.approx(0.026)]


@pytest.mark.parametrize("currency", ["USD", "UST"])
@pytest.mark.parametrize("book", [WALL_AT_FLOOR, NO_WALL])
def test_at_floor_180_steps_to_025_single_2d(currency, book):
    c = _run(0.026, 180, book, currency, period=2)
    assert c.cancelled == [1]
    assert len(c.submitted) == 1
    assert _live(c) == [pytest.approx(0.025)]
    assert int(c.submitted[0]["period"]) == period_for_rate(0.025) == 2
    assert float(c.submitted[0]["amount"]) == pytest.approx(1000.0)


@pytest.mark.parametrize("book", [WALL_AT_FLOOR, NO_WALL])
def test_below_floor_hourly_steps_down_to_022(book):
    for rate, nxt in [(0.025, 0.024), (0.024, 0.023), (0.023, 0.022)]:
        c = _run(rate, 59, book)
        assert c.cancelled == [], rate
        assert _live(c) == [pytest.approx(rate)]
        c = _run(rate, 60, book)
        assert c.cancelled == [1], rate
        assert _live(c) == [pytest.approx(nxt)]
        assert int(c.submitted[0]["period"]) == 2
    # 已在 0.022:不再降
    c = _run(0.022, 600, book)
    assert c.cancelled == [] and _live(c) == [pytest.approx(0.022)]


@pytest.mark.parametrize("rate", [0.025, 0.024, 0.022])
def test_no_bounce_when_mode_a_wall_front_still_at_floor(rate):
    # 挂了 30 分钟 >= 10 分钟重扫,但墙前价仍是 0.026 → 不抬回
    c = _run(rate, 30, WALL_AT_FLOOR)
    assert c.cancelled == [] and _live(c) == [pytest.approx(rate)]


@pytest.mark.parametrize("rate", [0.025, 0.024, 0.022])
def test_no_bounce_in_mode_b(rate):
    c = _run(rate, 45, NO_WALL)
    assert c.cancelled == [] and _live(c) == [pytest.approx(rate)]


@pytest.mark.parametrize("book", [WALL_AT_FLOOR, NO_WALL])
def test_below_floor_steps_only_after_60_even_if_rescan_due(book):
    c = _run(0.024, 61, book)
    assert _live(c) == [pytest.approx(0.023)]


@pytest.mark.parametrize("rate", [0.025, 0.024])
def test_realign_up_when_mode_a_wall_front_above_floor(rate):
    c = _run(rate, 5, WALL_RECOVERED)
    assert c.cancelled == [] and _live(c) == [pytest.approx(rate)]  # 未满 10 分钟
    c = _run(rate, 11, WALL_RECOVERED)
    assert c.cancelled == [1]
    live = _live(c)
    # 重新对齐到墙前 0.027 的三档阶梯 0.026 / 0.027 / 0.028(下沿按阶梯规则可为 0.026)
    assert len(live) == 3 and assert_scattered(live, 0.027) is None


@pytest.mark.parametrize("rate", [0.025, 0.024, 0.022])
def test_restart_migration_keeps_valid_floor_break_offer(rate):
    for book in (WALL_AT_FLOOR, NO_WALL, WALL_RECOVERED):
        bot.LADDER_MIGRATED.clear()
        c = _run(rate, 5, book, restart=True)
        assert 1 not in c.cancelled, (rate, book)
        assert _live(c) == [pytest.approx(rate)]


def test_restart_migration_still_replaces_below_hard_floor_or_oversize():
    c = _run(0.020, 5, NO_WALL, restart=True)
    assert c.cancelled == [1]
    assert all(r >= 0.026 - 1e-9 for r in _live(c))
    bot.LADDER_MIGRATED.clear()
    c = _run(0.024, 5, NO_WALL, amount=1991.08, restart=True)
    assert c.cancelled == [1]
    assert all(float(s["amount"]) <= 1500 for s in c.submitted)


@pytest.mark.parametrize("rate", [0.020, 0.021])
def test_below_hard_floor_offer_is_lifted_to_normal_floor(rate):
    c = _run(rate, 30, NO_WALL)
    assert _live(c) == [pytest.approx(0.026)]


def test_new_funds_still_use_normal_floor():
    bot.LADDER_MIGRATED.update({"USD", "UST"})
    c = FakeClient(book=WALL_AT_FLOOR, available=1000.0)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.submitted and all(float(s["rate"]) * 100 >= 0.026 - 1e-9 for s in c.submitted)
