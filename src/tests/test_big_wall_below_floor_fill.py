"""2026-12-31 用户规则:低于保底的第一阶段基础墙金额 > 400 万时,直接以它为目标墙,挂到墙前优先成交。"""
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

# 当前盘口近似:USD 基础墙 0.014% 约 586 万;UST 基础墙 0.020% 约 864 万。第二阶段在 0.026 附近有目标。
USD_BIG = [_row(0.0140, 5_866_220), _row(0.0260, 60_000), _row(0.0270, 300_000)]
UST_BIG = [_row(0.0200, 8_644_697), _row(0.0260, 60_000), _row(0.0270, 300_000)]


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


def test_usd_big_wall_below_floor_becomes_target_and_new_funds_hang_wall_minus_undercut():
    s = mode_a_scan(USD_BIG, USD)
    assert s["path"] == BELOW_FLOOR_FILL_PATH
    assert s["target_rate"] == pytest.approx(0.014)
    assert wall_front_rate(s["target_rate"], USD, allow_below_floor=True) == pytest.approx(0.013)
    c = FakeClient(book=USD_BIG, available=2273.24)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert _rates(c) and all(r == pytest.approx(0.013) for r in _rates(c))
    assert all(int(x["period"]) == period_for_rate(0.013) == 2 for x in c.submitted)
    assert all(float(x["amount"]) <= 1500 for x in c.submitted)


def test_ust_big_wall_below_floor_becomes_target():
    s = mode_a_scan(UST_BIG, UST)
    assert s["path"] == BELOW_FLOOR_FILL_PATH and s["target_rate"] == pytest.approx(0.020)
    c = FakeClient(book=UST_BIG, available=5000.0)
    run_currency(c, "UST", dict(UST), dry_run=False, verbose=False)
    assert _rates(c) and all(r == pytest.approx(0.019) for r in _rates(c))
    assert all(int(x["period"]) == 2 for x in c.submitted)


@pytest.mark.parametrize("amount", [4_000_000, 3_000_000])
@pytest.mark.parametrize("currency", ["USD", "UST"])
def test_wall_of_4m_or_less_below_floor_still_skipped(amount, currency):
    book = [_row(0.0140, amount), _row(0.0270, 900_000)]
    cfg = USD if currency == "USD" else UST
    s = mode_a_scan(book, cfg)
    assert s["path"] != BELOW_FLOOR_FILL_PATH
    assert s["target_rate"] == pytest.approx(0.027)
    c = FakeClient(book=book, available=1000.0)
    run_currency(c, currency, dict(cfg), dry_run=False, verbose=False)
    assert _rates(c) and all(r >= 0.026 - 1e-9 for r in _rates(c))


def test_wall_above_floor_keeps_existing_behavior():
    # 基础墙 0.030 >= 1.5M:原有巨型墙直接插队,墙前 0.029
    s = mode_a_scan([_row(0.0300, 5_000_000)], USD)
    assert s["path"] == "direct" and wall_front_rate(s["target_rate"], USD) == pytest.approx(0.029)
    # 基础墙 0.026 正好在保底:不走低于保底的例外
    s = mode_a_scan([_row(0.0260, 5_000_000)], USD)
    assert s["path"] != BELOW_FLOOR_FILL_PATH
    assert wall_front_rate(0.0260, USD) == pytest.approx(0.026)


def test_p3_compensation_kept_for_big_wall_below_floor():
    assert wall_front_rate(0.020, USD, from_p3=True, allow_below_floor=True) == pytest.approx(0.018)
    assert wall_front_rate(0.020, USD, from_p3=True) == pytest.approx(0.026)


@pytest.mark.parametrize("currency,book,front", [("USD", USD_BIG, 0.013), ("UST", UST_BIG, 0.019)])
def test_existing_offers_above_big_wall_are_repriced_to_front(currency, book, front):
    now = time.time() * 1000
    offers = [_offer(1, 0.026, 3, now, period=2, amount=1136.62),
              _offer(2, 0.026, 3, now, period=2, amount=1136.62)]
    c = FakeClient(offers=offers, book=book, available=0.0)
    run_currency(c, currency, dict(USD if currency == "USD" else UST), dry_run=False, verbose=False)
    assert sorted(c.cancelled) == [1, 2]
    assert _live(c) == [(pytest.approx(front), 2), (pytest.approx(front), 2)]
    assert sum(abs(float(o[4])) for o in c.offers) == pytest.approx(2273.24)


@pytest.mark.parametrize("age", [5, 30, 81, 200, 600])
def test_offer_at_front_below_hard_floor_is_not_lifted(age):
    now = time.time() * 1000
    c = FakeClient(offers=[_offer(1, 0.013, age, now, period=2, amount=1136.62)], book=USD_BIG, available=0.0)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == [] and _live(c) == [(pytest.approx(0.013), 2)]


def test_restart_migration_keeps_offer_at_big_wall_front():
    bot.LADDER_MIGRATED.clear()
    now = time.time() * 1000
    c = FakeClient(offers=[_offer(1, 0.019, 5, now, period=2, amount=1400.0)], book=UST_BIG, available=0.0)
    run_currency(c, "UST", dict(UST), dry_run=False, verbose=False)
    assert c.cancelled == [] and _live(c) == [(pytest.approx(0.019), 2)]


def test_floors_still_apply_when_exception_off():
    now = time.time() * 1000
    no_wall = [_row(0.0250, 60_000), _row(0.0280, 300_000), _row(0.0330, 300_000)]
    c = FakeClient(offers=[_offer(1, 0.020, 30, now, period=2)], book=no_wall, available=0.0)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert _live(c) == [(pytest.approx(0.026), 2)]
    # 例外关闭(阈值设 0)时,> 400 万的低墙仍跳过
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
