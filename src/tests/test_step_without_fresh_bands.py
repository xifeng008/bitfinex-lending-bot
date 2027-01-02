"""近 1 小时无 30 天期成交(bands_mode=cached/none)时,既有挂单仍按时间降价(深度价不可用时也不冻结)。

执行: python -m pytest -q
"""
from __future__ import annotations
from conftest import assert_scattered

import json
import time

import pytest

from lending import bot
from lending.bot import (
    OFFER_AT_FLOOR_SINCE,
    OFFER_BORN,
    OFFER_IDLE_SINCE,
    OFFER_MARKET,
    OFFER_START_RATE,
    run_currency,
)
from lending.pricing import _BANDS_CACHE

CFG = json.loads(open("config.json", encoding="utf-8").read())["currencies"]["USD"]
FRR = 0.000359751  # 牌价 FRR 0.0359751%/日
LOW_BOOK_RATE = 0.00013  # 订单簿/清算的廉价档,绝不能被拿来定价


def _offer(oid: int, rate_pct: float, age_min: float, now_ms: float, period: int = 30,
           amount: float = 481.42) -> list:
    row = [None] * 16
    row[0] = oid
    row[2] = int(now_ms - age_min * 60_000)
    row[4] = amount
    row[14] = rate_pct / 100
    row[15] = period
    return row


class FakeClient:
    def __init__(self, offers, trades_mode: str, book=None):
        self.offers = offers
        self.trades_mode = trades_mode  # "fresh" | "empty"
        self.book = book
        self.submitted: list[dict] = []
        self.cancelled: list[int] = []
        self._next_id = 9000

    def auth(self, path, body=None):
        if path.startswith("auth/r/funding/offers/"):
            return [list(o) for o in self.offers]
        if path.startswith("auth/r/funding/loans/") or path.startswith("auth/r/funding/credits/"):
            return []
        if path == "auth/r/wallets":
            return [["funding", "USD", 11072.88, None, 0.22]]
        if path == "auth/w/funding/offer/cancel":
            self.cancelled.append(int(body["id"]))
            return [0, "fon-req", None, None, None, None, "SUCCESS", ""]
        if path == "auth/w/funding/offer/submit":
            self._next_id += 1
            self.submitted.append(dict(body))
            row = [None] * 16
            row[0] = self._next_id
            return [0, "fon-req", None, None, row, None, "SUCCESS", ""]
        raise AssertionError(f"unexpected auth {path}")

    def public(self, path):
        now_ms = time.time() * 1000
        if path.startswith("ticker/"):
            return [FRR] + [0] * 10
        if path.startswith("trades/"):
            if self.trades_mode == "fresh":
                # 30 天期成交在廉价档:fresh 时清算价也不得把阶梯一轮砍到底
                return [[1, int(now_ms - 60_000), -500.0, LOW_BOOK_RATE, 30]]
            # 只有 2 天期成交 → 30 天期成交带为空 → cached / none
            return [[2, int(now_ms - 60_000), -500.0, LOW_BOOK_RATE, 2]]
        if path.startswith("book/"):
            if self.book is not None:
                return self.book
            return [[LOW_BOOK_RATE, 30, 1, 5e5], [LOW_BOOK_RATE, 30, -1, 5e5]]  # 合计 100 万,不超过低于保底墙前门槛
        if path.startswith("candles/"):
            return []
        raise AssertionError(f"unexpected public {path}")


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(bot.time, "sleep", lambda *_: None)
    for t in (OFFER_BORN, OFFER_MARKET, OFFER_START_RATE, OFFER_IDLE_SINCE, OFFER_AT_FLOOR_SINCE):
        t.clear()
    _BANDS_CACHE.clear()
    bot.LAST_DUST_AT.clear()
    bot.LADDER_MIGRATED.update({"USD", "UST"})  # 既有用例针对新规则上线后的常态轮次
    bot.OFFER_CENTER.clear()
    yield
    for t in (OFFER_BORN, OFFER_MARKET, OFFER_START_RATE, OFFER_IDLE_SINCE, OFFER_AT_FLOOR_SINCE):
        t.clear()
    _BANDS_CACHE.clear()


def _run(client):
    run_currency(client, "USD", dict(CFG), dry_run=False, verbose=False)


def _prepare(mode: str, offers) -> FakeClient:
    if mode == "cached":
        # 先跑一轮 fresh,把成交带写进进程内缓存
        warm = FakeClient([], "fresh")
        _run(warm)
        assert _BANDS_CACHE.get("fUSD")
        for t in (OFFER_BORN, OFFER_MARKET, OFFER_START_RATE, OFFER_IDLE_SINCE, OFFER_AT_FLOOR_SINCE):
            t.clear()
    client = FakeClient(offers, "fresh" if mode == "fresh" else "empty")
    return client


def _submitted_rates(client) -> list[float]:
    return [round(float(s["rate"]) * 100, 7) for s in client.submitted]


@pytest.mark.parametrize("mode", ["cached", "none", "fresh"])
def test_offer_aged_over_2h_steps_down_regardless_of_bands_mode(mode):
    # 深度价不可用(订单簿只有廉价档但累计目标存在;这里簿的正数档 0.013 < 挂价),
    # 挂满 40 分钟后降 0.0008,且不依赖 30 天期成交。
    now_ms = time.time() * 1000
    client = _prepare(mode, [_offer(1, 0.0359751, 130, now_ms)])
    _run(client)
    assert client.cancelled == [1]
    assert _submitted_rates(client) == [pytest.approx(0.0351751, abs=1e-7)]
    assert int(client.submitted[0]["period"]) == 120  # 0.0351751 > 0.030 → 120 天


@pytest.mark.parametrize("mode", ["cached", "none"])
def test_offer_under_2h_is_left_alone_when_not_fresh(mode):
    now_ms = time.time() * 1000
    client = _prepare(mode, [_offer(1, 0.0359751, 29, now_ms)])
    _run(client)
    assert client.cancelled == []
    assert client.submitted == []


@pytest.mark.parametrize("mode", ["cached", "none"])
def test_one_step_per_reprice_even_if_many_steps_overdue(mode):
    now_ms = time.time() * 1000
    client = _prepare(mode, [_offer(1, 0.0340178, 6 * 60, now_ms)])
    _run(client)
    assert _submitted_rates(client) == [pytest.approx(0.0340178 - 0.0008, abs=1e-7)]


@pytest.mark.parametrize("mode", ["cached", "none"])
def test_floor_020_is_respected_when_not_fresh(mode):
    now_ms = time.time() * 1000
    client = _prepare(mode, [_offer(1, 0.0204, 130, now_ms, period=2)])
    _run(client)
    assert _submitted_rates(client) == [pytest.approx(0.026, abs=1e-9)]
    assert int(client.submitted[0]["period"]) == 2


@pytest.mark.parametrize("mode", ["cached", "none"])
def test_at_floor_020_never_drops_lower_even_after_24h(mode):
    now_ms = time.time() * 1000
    # 保底 0.026:0.020 的挂单抬回 0.026,之后不再低于 0.026
    client = _prepare(mode, [_offer(1, 0.020, 25 * 60, now_ms, period=2)])
    _run(client)
    assert _submitted_rates(client) == [pytest.approx(0.026, abs=1e-9)]
    # 两段式保底:0.026 挂满 180 分钟后降到 0.025(单档、2 天)
    client2 = _prepare(mode, [_offer(2, 0.026, 60 * 60, now_ms, period=4)])
    _run(client2)
    assert _submitted_rates(client2) == [pytest.approx(0.025, abs=1e-9)]
    assert int(client2.submitted[0]["period"]) == 2


@pytest.mark.parametrize("mode", ["cached", "none"])
def test_no_orderbook_clearing_or_market_switch_when_not_fresh(mode, monkeypatch):
    """非 fresh 时不得计算清算价/最佳 bid;廉价订单簿不会把挂单砸下去。"""
    def boom(*a, **k):
        raise AssertionError("clearing/bid must not be computed when bands are not fresh")
    now_ms = time.time() * 1000
    client = _prepare(mode, [_offer(1, 0.0359751, 130, now_ms)])
    # 预热(fresh)之后才禁止这些函数,确保非 fresh 轮不会调用
    monkeypatch.setattr(bot, "clearing_rate", boom)
    monkeypatch.setattr(bot, "best_lend_bid", boom)
    monkeypatch.setattr(bot, "should_switch_to_short", boom)
    monkeypatch.setattr(bot, "restore_long_market", boom)
    _run(client)
    rates = _submitted_rates(client)
    assert rates == [pytest.approx(0.0351751, abs=1e-7)]
    assert all(r > LOW_BOOK_RATE * 100 for r in rates)


@pytest.mark.parametrize("mode", ["cached", "none"])
def test_new_funds_still_start_at_frr_when_not_fresh(mode):
    client = _prepare(mode, [])
    client.auth = (lambda orig: (lambda path, body=None: (
        [["funding", "USD", 11072.88, None, 11072.88]] if path == "auth/r/wallets"
        else orig(path, body))))(client.auth)
    _run(client)
    rates = _submitted_rates(client)
    assert len(rates) == 9  # 11072.88 按单笔 1500 拆成 8 份,再按阶梯三档
    assert all(float(s["amount"]) <= 1500 for s in client.submitted)
    # 模式 B 起挂不再跟 FRR:深度价低或取不到时起挂 0.035,阶梯 0.034 / 0.035 / 0.036
    assert_scattered(rates, 0.034)  # 模式 B 起挂 0.034,分散在 [0.034, 0.035]


@pytest.mark.parametrize("mode", ["cached", "none"])
def test_short_period_offer_at_floor_not_churned_by_cached_band(mode):
    """4 天期、已在深度价下方的单:缓存里有 30 天带也不能触发改挂回长天期。"""
    now_ms = time.time() * 1000
    client = _prepare(mode, [_offer(1, 0.026, 29, now_ms, period=4)])
    _run(client)
    assert client.cancelled == []
    assert client.submitted == []
