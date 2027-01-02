"""2026-12-31 用户规则:低于保底 0.026% 的第一阶段基础墙金额超过门槛时,直接以它为目标墙,挂到墙前优先成交。

2027-01-01 门槛由 3,000,000 降为 1,500,000。
USD、UST 相同;严格大于 1,500,000 才生效;墙前价 = 墙 - 0.001%(P3 为 - 0.0015%),可低于 0.022%。
"""
from __future__ import annotations

import json
import time

import pytest

from lending import bot
from lending.bot import run_currency
from lending.pricing import BELOW_FLOOR_FILL_PATH, mode_a_scan, period_for_rate, wall_front_rate
from test_wall_sniper import FakeClient, _loan, _offer, _row

CFG = json.loads(open("config.json", encoding="utf-8").read())["currencies"]
USD = dict(CFG["USD"])
UST = dict(CFG["UST"])

# 近似当前盘口:USD 基础墙 0.014%,UST 基础墙 0.020%,都远超 150 万;0.026 附近另有第二阶段目标。
USD_BIG = [_row(0.0140, 6_250_000), _row(0.0260, 60_000), _row(0.0270, 300_000)]
UST_BIG = [_row(0.0200, 8_670_000), _row(0.0260, 60_000), _row(0.0270, 300_000)]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(bot.time, "sleep", lambda *_: None)
    for t in (bot.OFFER_BORN, bot.OFFER_MARKET, bot.OFFER_START_RATE, bot.OFFER_IDLE_SINCE,
              bot.OFFER_AT_FLOOR_SINCE, bot.OFFER_CENTER):
        t.clear()
    bot.DEAD_WALL_FRONT.clear()
    bot.LAST_DUST_AT.clear()
    bot.LADDER_MIGRATED.update({"USD", "UST"})
    yield


def _live(c):
    return sorted((round(float(o[14]) * 100, 7), int(o[15])) for o in c.offers)


def _rates(c):
    return [round(float(s["rate"]) * 100, 7) for s in c.submitted]


@pytest.mark.parametrize("currency,book,wall,front", [("USD", USD_BIG, 0.014, 0.013), ("UST", UST_BIG, 0.020, 0.019)])
def test_big_wall_below_floor_becomes_target_and_new_funds_hang_in_front(currency, book, wall, front):
    cfg = USD if currency == "USD" else UST
    s = mode_a_scan(book, cfg)
    assert s["path"] == BELOW_FLOOR_FILL_PATH and s["target_rate"] == pytest.approx(wall)
    assert wall_front_rate(s["target_rate"], cfg, allow_below_floor=True) == pytest.approx(front)
    c = FakeClient(book=book, available=4500.0)
    run_currency(c, currency, dict(cfg), dry_run=False, verbose=False)
    assert _rates(c) and all(r == pytest.approx(front) for r in _rates(c))  # 单档,不套阶梯
    assert all(int(x["period"]) == period_for_rate(front) == 2 for x in c.submitted)
    assert all(float(x["amount"]) <= 1500 for x in c.submitted)
    assert sum(float(x["amount"]) for x in c.submitted) == pytest.approx(4500.0)


@pytest.mark.parametrize("amount", [1_500_000, 1_000_001, 1_000_000, 900_000])
@pytest.mark.parametrize("currency", ["USD", "UST"])
def test_wall_of_1_5m_or_less_below_floor_still_skipped(amount, currency):
    cfg = USD if currency == "USD" else UST
    book = [_row(0.0140, amount), _row(0.0270, 900_000)]
    s = mode_a_scan(book, cfg)
    assert s["path"] != BELOW_FLOOR_FILL_PATH
    assert s["target_rate"] == pytest.approx(0.027)
    c = FakeClient(book=book, available=1000.0)
    run_currency(c, currency, dict(cfg), dry_run=False, verbose=False)
    assert _rates(c) and all(r >= 0.026 - 1e-9 for r in _rates(c))


@pytest.mark.parametrize("amount", [1_500_001, 2_500_000, 3_000_000, 3_000_001])
@pytest.mark.parametrize("currency", ["USD", "UST"])
def test_wall_above_1_5m_qualifies(amount, currency):
    # 2,500,000 与刚好 3,000,000 在旧 300 万门槛下会被跳过,现在改为挂墙前
    cfg = USD if currency == "USD" else UST
    s = mode_a_scan([_row(0.0140, amount), _row(0.0270, 900_000)], cfg)
    assert s["path"] == BELOW_FLOOR_FILL_PATH and s["target_rate"] == pytest.approx(0.014)


@pytest.mark.parametrize("currency", ["USD", "UST"])
def test_wall_between_1_5m_and_3m_below_floor_hangs_in_front(currency):
    cfg = USD if currency == "USD" else UST
    book = [_row(0.0140, 2_500_000), _row(0.0270, 900_000)]
    c = FakeClient(book=book, available=1000.0)
    run_currency(c, currency, dict(cfg), dry_run=False, verbose=False)
    assert _rates(c) == [pytest.approx(0.013)]


def test_front_can_go_below_hard_floor():
    # 墙 0.020 → 墙前 0.019 < 0.022;墙 0.015 → 0.014
    c = FakeClient(book=[_row(0.0150, 4_000_000), _row(0.0270, 900_000)], available=1000.0)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert _rates(c) == [pytest.approx(0.014)]


def test_wall_at_or_above_floor_keeps_existing_behavior():
    s = mode_a_scan([_row(0.0300, 5_000_000)], USD)
    assert s["path"] == "direct" and wall_front_rate(s["target_rate"], USD) == pytest.approx(0.029)
    s = mode_a_scan([_row(0.0260, 5_000_000)], USD)
    assert s["path"] != BELOW_FLOOR_FILL_PATH
    assert wall_front_rate(0.0260, USD) == pytest.approx(0.026)


def test_p3_compensation_kept_for_big_wall_below_floor():
    assert wall_front_rate(0.020, USD, from_p3=True, allow_below_floor=True) == pytest.approx(0.0185)
    assert wall_front_rate(0.020, USD, from_p3=True) == pytest.approx(0.026)


@pytest.mark.parametrize("currency,book", [("USD", USD_BIG), ("UST", UST_BIG)])
def test_existing_offer_above_front_waits_10_minutes(currency, book):
    now = time.time() * 1000
    c = FakeClient(offers=[_offer(1, 0.026, 5, now, period=2, amount=1136.62)], book=book, available=0.0)
    run_currency(c, currency, dict(USD if currency == "USD" else UST), dry_run=False, verbose=False)
    assert c.cancelled == [] and _live(c) == [(pytest.approx(0.026), 2)]


@pytest.mark.parametrize("currency,book,front", [("USD", USD_BIG, 0.013), ("UST", UST_BIG, 0.019)])
@pytest.mark.parametrize("rate,age", [(0.026, 11), (0.026, 200), (0.024, 30), (0.022, 90)])
def test_existing_offers_above_front_realign_after_10_minutes(currency, book, front, rate, age):
    now = time.time() * 1000
    offers = [_offer(1, rate, age, now, period=2, amount=1136.62),
              _offer(2, rate, age, now, period=2, amount=1136.62)]
    c = FakeClient(offers=offers, book=book, available=0.0)
    run_currency(c, currency, dict(USD if currency == "USD" else UST), dry_run=False, verbose=False)
    assert sorted(c.cancelled) == [1, 2]
    assert _live(c) == [(pytest.approx(front), 2), (pytest.approx(front), 2)]
    assert sum(abs(float(o[4])) for o in c.offers) == pytest.approx(2273.24)


@pytest.mark.parametrize("age", [5, 30, 81, 200, 600])
@pytest.mark.parametrize("rate", [0.013, 0.012])
def test_offer_at_or_below_front_is_not_lifted_or_stepped(age, rate):
    now = time.time() * 1000
    c = FakeClient(offers=[_offer(1, rate, age, now, period=2, amount=1136.62)], book=USD_BIG, available=0.0)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == [] and _live(c) == [(pytest.approx(rate), 2)]


def test_restart_migration_keeps_offer_at_big_wall_front():
    bot.LADDER_MIGRATED.clear()
    now = time.time() * 1000
    c = FakeClient(offers=[_offer(1, 0.019, 5, now, period=2, amount=1400.0)], book=UST_BIG, available=0.0)
    run_currency(c, "UST", dict(UST), dry_run=False, verbose=False)
    assert c.cancelled == [] and _live(c) == [(pytest.approx(0.019), 2)]


def test_restart_migration_does_not_lift_front_offer_below_hard_floor():
    bot.LADDER_MIGRATED.clear()
    now = time.time() * 1000
    c = FakeClient(offers=[_offer(1, 0.013, 30, now, period=2, amount=1400.0)], book=USD_BIG, available=0.0)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == [] and _live(c) == [(pytest.approx(0.013), 2)]


def test_when_big_wall_gone_offer_below_hard_floor_returns_to_normal_floor():
    now = time.time() * 1000
    gone = [_row(0.0140, 1_000_000), _row(0.0270, 900_000)]
    c = FakeClient(offers=[_offer(1, 0.013, 30, now, period=2, amount=1136.62)], book=gone, available=0.0)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert _live(c) == [(pytest.approx(0.026), 2)]


def test_floors_still_apply_when_exception_off():
    now = time.time() * 1000
    no_wall = [_row(0.0250, 60_000), _row(0.0280, 300_000), _row(0.0330, 200_000)]
    c = FakeClient(offers=[_offer(1, 0.020, 30, now, period=2)], book=no_wall, available=0.0)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert _live(c) == [(pytest.approx(0.026), 2)]
    cfg = dict(USD, wall_below_floor_fill_amount=0)
    assert mode_a_scan(USD_BIG, cfg)["path"] != BELOW_FLOOR_FILL_PATH


def test_used_loans_untouched():
    now = time.time() * 1000
    c = FakeClient(offers=[_offer(1, 0.026, 20, now, period=2, amount=1136.62)],
                   loans=[_loan(11, 0.01)], credits=[_loan(21, 0.012, amount=1068.71)],
                   book=USD_BIG, available=0.0)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.closed == []
    assert _live(c) == [(pytest.approx(0.013), 2)]
