"""2026-12-30 规则:单笔上限 1500、所有挂单保底 0.026%/日、R >= 0.0265 时三档阶梯、上线时一次性重挂。"""
from __future__ import annotations
from conftest import assert_scattered

import json
import time

import pytest

from lending import bot
from lending.bot import run_currency
from lending.pricing import (
    ladder_rung_rates,
    period_for_rate,
    plan_ladder_offers,
    split_amount,
)
from test_wall_sniper import FakeClient, _offer, _row, _submitted, USD_THICK

CFG = json.loads(open("config.json", encoding="utf-8").read())["currencies"]
USD = dict(CFG["USD"])
UST = dict(CFG["UST"])
LADDER = [pytest.approx(0.026), pytest.approx(0.027), pytest.approx(0.028)]


NO_WALL = [_row(0.0250, 60_000), _row(0.0280, 300_000), _row(0.0330, 200_000)]  # 模式 B,起挂 0.035


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(bot.time, "sleep", lambda *_: None)
    for t in (bot.OFFER_BORN, bot.OFFER_MARKET, bot.OFFER_START_RATE, bot.OFFER_IDLE_SINCE,
              bot.OFFER_AT_FLOOR_SINCE, bot.OFFER_CENTER):
        t.clear()
    bot.DEAD_WALL_FRONT.clear()
    bot.LADDER_MIGRATED.clear()
    yield


def test_config_size_and_floors():
    for c in (USD, UST):
        assert c["max_offer_size"] == 1500
        assert c["min_offer_size"] == 150
        assert c["min_dust_consolidate_size"] == 5.0
        assert c["min_daily_rate_pct"] == 0.026
        assert c["absolute_min_daily_rate_pct"] == 0.022
        assert c["mode_b_min_daily_rate_pct"] == 0.026
        assert c["recall_unused_loans"] is False


def test_ladder_rates_rules():
    # 分散区间端点:最低 R,最高 R+0.001;不再包含 R-0.001
    assert ladder_rung_rates(0.030, USD) == [pytest.approx(0.030), pytest.approx(0.031)]
    assert ladder_rung_rates(0.0265, USD) == [pytest.approx(0.0265), pytest.approx(0.0275)]
    assert ladder_rung_rates(0.0264, USD) == [pytest.approx(0.0264)]
    assert ladder_rung_rates(0.0260, USD) == [pytest.approx(0.026)]
    assert ladder_rung_rates(0.0200, USD) == [pytest.approx(0.026)]
    assert ladder_rung_rates(0.030, UST) == [pytest.approx(0.030), pytest.approx(0.031)]


def test_ladder_split_amounts():
    plan = plan_ladder_offers(1991.08, 0.029, USD)
    assert [a for a, _ in plan] == [pytest.approx(663.70), pytest.approx(663.69), pytest.approx(663.69)]
    assert_scattered([r for _, r in plan], 0.029)
    assert all(r + 1e-9 >= 0.029 for _, r in plan)  # 不低于 R,没有 0.028
    # 不够三笔各 150:仍拆成两笔,利率都在 [R, R+0.001]
    two = plan_ladder_offers(400, 0.030, USD)
    assert len(two) == 2
    assert_scattered([r for _, r in two], 0.030)
    one = plan_ladder_offers(299, 0.030, USD)
    assert len(one) == 1
    assert_scattered([r for _, r in one], 0.030)
    # 单档且超过 1500:按 1500 拆,利率仍是 R
    single = plan_ladder_offers(2000, 0.026, USD)
    assert len(single) == 2 and all(a <= 1500 and r == pytest.approx(0.026) for a, r in single)
    big = plan_ladder_offers(10_000, 0.030, USD)
    assert all(150 <= a <= 1500 for a, _ in big)
    assert sum(a for a, _ in big) == pytest.approx(10_000)
    assert_scattered([r for _, r in big], 0.030)
    assert max(split_amount(10_000, USD)) <= 1500


def test_random_scatter_uses_interior_and_varies():
    import random
    from lending.pricing import random_ladder_rates
    seen = set()
    interior = False
    for seed in range(40):
        rates = random_ladder_rates(3, 0.030, 0.031, rng=random.Random(seed))
        assert len(rates) == 3
        assert_scattered(rates, 0.030)
        seen.update(rates)
        if any(0.030 + 1e-6 < r < 0.031 - 1e-6 for r in rates):
            interior = True
    assert interior
    assert len(seen) > 3  # 不是只落在固定几个档上
    # 同一随机源可复现,不同种子会变化
    a = random_ladder_rates(5, 0.030, 0.031, rng=random.Random(1))
    b = random_ladder_rates(5, 0.030, 0.031, rng=random.Random(1))
    c = random_ladder_rates(5, 0.030, 0.031, rng=random.Random(2))
    assert a == b and a != c


def test_scattered_offer_stays_on_wall_and_shifts_with_center():
    from lending.pricing import ladder_rung_index, ladder_shifted_rate
    assert ladder_rung_index(0.0304, 0.030, USD) == 0
    assert ladder_rung_index(0.0310, 0.030, USD) == 0
    assert ladder_rung_index(0.0290, 0.030, USD) is None  # 旧下沿 R-0.001 不算在分散区间内
    assert ladder_rung_index(0.0312, 0.030, USD) is None
    # 平移保留相对偏移 0.0004
    assert ladder_shifted_rate(0.0304, 0.030, 0.032, USD) == pytest.approx(0.0324)
    # 新中心低于触发值时合并到新中心
    assert ladder_shifted_rate(0.0304, 0.030, 0.0260, USD) == pytest.approx(0.0260)


def test_migration_replaces_existing_ust_offer_once_and_restart_does_not_repeat():
    now = time.time() * 1000
    c = FakeClient(offers=[_offer(1, 0.0290, 20, now, period=4, amount=1991.08)], book=USD_THICK, available=0.0)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == [1]
    subs = _submitted(c)
    assert len(subs) == 3
    assert_scattered([r for _, r, _ in subs], 0.027)
    assert all(a <= 1500 for a, _, _ in subs)
    assert sum(a for a, _, _ in subs) == pytest.approx(1991.08)
    # 下一轮不再撤
    c.cancelled.clear(); c.submitted.clear()
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == [] and c.submitted == []
    # 进程重启:阶梯已符合新规则,不再撤单重挂
    bot.LADDER_MIGRATED.clear(); bot.OFFER_CENTER.clear(); bot.OFFER_BORN.clear()
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == [] and c.submitted == []


def test_migration_never_touches_loans_or_credits():
    now = time.time() * 1000
    loan = [None] * 22
    loan[0], loan[2], loan[5], loan[11], loan[12] = 77, 1, 1000.0, 0.0001, 2
    c = FakeClient(offers=[_offer(1, 0.0200, 20, now, period=2, amount=800)], loans=[loan], credits=[loan],
                   book=USD_THICK, available=0.0)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.closed == []
    assert c.cancelled == [1]


def test_below_trigger_places_single_rate_at_floor():
    # 模式 A 墙前 0.026:R < 0.0265,单档
    book = [_row(0.0140, 1_000_000), _row(0.0260, 60_000), _row(0.0270, 300_000)]
    c = FakeClient(book=book, available=1000.0)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    rates = [r for _, r, _ in _submitted(c)]
    assert rates and all(r == pytest.approx(0.026) for r in rates)
    assert all(p == period_for_rate(0.026) == 2 for _, _, p in _submitted(c))


def test_each_rung_uses_its_own_period():
    c = FakeClient(book=NO_WALL, available=3000.0)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    subs = _submitted(c)
    assert len(subs) == 3
    assert_scattered([r for _, r, _ in subs], 0.035)
    assert [p for _, _, p in subs] == [120, 120, 120]
    assert all(a <= 1500 for a, _, _ in subs)
