"""2027-01-02:模式 A 第一阶段累计卖盘 60 万条件(USD、UST)。"""
import copy
import json
import time

import pytest

from conftest import assert_scattered
from lending import bot
from lending.bot import run_currency
from lending.pricing import (
    BELOW_FLOOR_FILL_PATH,
    _BANDS_CACHE,
    mode_a_scan,
    mode_a_target,
    wall_front_rate,
)

CFG_ALL = json.loads(open("config.json", encoding="utf-8").read())["currencies"]
currencies = pytest.mark.parametrize("currency", ["USD", "UST"])


def cfg_of(currency, **over):
    return {**CFG_ALL[currency], **over}


def row(rate, amount, period=2):
    return [rate / 100, period, 1, amount]


def book(*levels):
    return [row(rate, amount) for rate, amount in levels]


def small_cum_book(currency):
    # USD、UST 单桶基础墙均为 50 万;两种币都用小于 50 万的桶来单独测试累计条件。
    if currency == "USD":
        return book((0.028, 110_000), (0.029, 160_000), (0.030, 164_000),
                    (0.031, 374_000), (0.033, 6_100_000))
    return book((0.028, 100_000), (0.029, 200_000), (0.030, 200_000),
                (0.031, 308_000), (0.033, 6_100_000))


class FakeClient:
    def __init__(self, book, offers=(), credits=(), available=0):
        self.book = book
        self.offers = [list(o) for o in offers]
        self.credits = [list(c) for c in credits]
        self.available = available
        self.submitted = []
        self.cancelled = []
        self.calls = []

    def auth(self, path, body=None):
        self.calls.append(path)
        if path.startswith("auth/r/funding/offers/"):
            return [list(o) for o in self.offers]
        if path.startswith("auth/r/funding/credits/"):
            return [list(c) for c in self.credits]
        if path.startswith("auth/r/funding/loans/"):
            return []
        if path == "auth/r/wallets":
            return [["funding", "USD", 0, None, self.available],
                    ["funding", "UST", 0, None, self.available]]
        if path == "auth/w/funding/offer/cancel":
            oid = body["id"]
            self.cancelled.append(oid)
            for o in self.offers:
                if o[0] == oid:
                    self.available += abs(float(o[4]))
            self.offers = [o for o in self.offers if o[0] != oid]
            return [0, "x", None, None, None, None, "SUCCESS", ""]
        if path == "auth/w/funding/offer/submit":
            self.submitted.append(dict(body))
            self.available -= float(body["amount"])
            return [0, "x", None, None, None, None, "SUCCESS", ""]
        if path.startswith("auth/w/"):
            raise AssertionError(f"unexpected write: {path}")
        return []

    def public(self, path):
        now_ms = time.time() * 1000
        if path.startswith("ticker/"):
            return [0.00036] + [0] * 10
        if path.startswith("trades/"):
            return [[1, int(now_ms - 60_000), -500.0, 0.0003, 30]]
        if path.startswith("book/"):
            return [list(r) for r in self.book]
        if path.startswith("candles/"):
            return []
        raise AssertionError(path)


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(bot.time, "sleep", lambda *_: None)
    tables = (bot.OFFER_BORN, bot.OFFER_MARKET, bot.OFFER_START_RATE, bot.OFFER_IDLE_SINCE, bot.OFFER_AT_FLOOR_SINCE)
    for t in tables:
        t.clear()
    _BANDS_CACHE.clear()
    bot.LAST_DUST_AT.clear()
    bot.LADDER_MIGRATED.update({"USD", "UST"})
    bot.OFFER_CENTER.clear()
    bot.DEAD_WALL_FRONT.clear()
    yield
    for t in tables:
        t.clear()
    bot.DEAD_WALL_FRONT.clear()


def test_config_declares_cumulative_threshold_for_both_currencies():
    for currency in ("USD", "UST"):
        assert CFG_ALL[currency]["wall_cum_base_amount"] == 600_000
        assert CFG_ALL[currency]["wall_direct_front_min_amount"] == 1_000_000


@currencies
@pytest.mark.parametrize("missing", [None, "absent", ""])
def test_cumulative_direct_front_run_with_default(currency, missing):
    cfg = cfg_of(currency)
    if missing == "absent":
        cfg.pop("wall_cum_base_amount")
    elif missing is None or missing == "":
        cfg["wall_cum_base_amount"] = missing
    b = list(reversed(small_cum_book(currency)))  # 与订单簿输入顺序无关
    scan = mode_a_scan(b, cfg)
    assert scan["base_bucket"] == 31
    assert scan["base_rate"] == pytest.approx(0.031)
    assert scan["base_amount"] == pytest.approx(374_000 if currency == "USD" else 308_000)
    assert scan["base_cum_amount"] == pytest.approx(808_000)
    assert scan["base_trigger"] == "cum"
    assert scan["path"] == "direct"
    assert scan["target_rate"] == pytest.approx(0.031)
    assert scan["cum_at_target"] == pytest.approx(808_000)
    assert "累计卖盘达 600,000 直接插队" in scan["reason"]
    assert wall_front_rate(scan["target_rate"], cfg) == pytest.approx(0.030)


@currencies
def test_below_threshold_continues_and_exact_threshold_triggers(currency):
    cfg = cfg_of(currency)
    # 补足到 599,999,每桶都小于单桶门槛 50 万
    levels = [(0.027, 300_000), (0.028, 200_000), (0.029, 99_999)]
    scan = mode_a_scan(book(*levels, (0.031, 6_100_000)), cfg)
    assert scan["base_bucket"] == 31 and scan["base_trigger"] == "single"
    assert scan["target_rate"] == pytest.approx(0.031) and scan["path"] == "direct"
    assert wall_front_rate(scan["target_rate"], cfg) == pytest.approx(0.030)

    none = mode_a_scan(book(*levels, (0.026, -5_000_000)), cfg)
    assert none["base_bucket"] is None and none["target_rate"] is None

    for last in (100_000, 100_001, 200_000):
        hit_levels = levels[:-1] + [(0.029, last)]
        hit = mode_a_scan(book(*hit_levels, (0.031, 6_100_000)), cfg)
        assert hit["base_bucket"] == 29 and hit["base_trigger"] == "cum"
        assert hit["base_cum_amount"] == pytest.approx(500_000 + last)
        assert hit["path"] == "direct"
        assert hit["target_rate"] == pytest.approx(0.029)
        assert wall_front_rate(hit["target_rate"], cfg) == pytest.approx(0.028)

    later = mode_a_scan(book(*levels, (0.030, 5_000), (0.033, 6_100_000)), cfg)
    assert later["base_bucket"] == 30 and later["base_trigger"] == "cum"


@currencies
def test_cumulative_below_floor_does_not_break_floor(currency):
    cfg = cfg_of(currency)
    low = [(0.015, 400_000), (0.018, 400_000)] if currency == "USD" else [
        (0.015, 200_000), (0.017, 200_000), (0.018, 200_000)]
    scan = mode_a_scan(book(*low, (0.025, 30_000), (0.026, 60_000)), cfg)
    assert scan["base_bucket"] == 18
    assert scan["base_cum_amount"] == pytest.approx(800_000 if currency == "USD" else 600_000)
    assert scan["base_trigger"] == "cum"
    assert scan["path"] == "normal"
    assert scan["start_bucket"] == 26
    assert scan["target_rate"] == pytest.approx(0.026)
    assert wall_front_rate(scan["target_rate"], cfg) >= 0.026 - 1e-9

    # 累计在保底以下已经达标,且保底以上没有卖盘 → 不低挂
    only_low = mode_a_scan(book(*low), cfg)
    assert only_low["start_bucket"] == 26 and only_low["target_rate"] is None

    # 累计跨越保底:低利率卖盘也计入,正好在 0.026% 达标
    at_floor = mode_a_scan(book((0.020, 200_000), (0.024, 200_000), (0.025, 100_000), (0.026, 100_000)), cfg)
    assert at_floor["base_bucket"] == 26 and at_floor["path"] == "direct"
    assert wall_front_rate(at_floor["target_rate"], cfg) == pytest.approx(0.026)


@currencies
def test_cumulative_above_cap_falls_back_to_mode_b(currency):
    cfg = cfg_of(currency)
    low = [(0.029, 200_000), (0.030, 200_000), (0.031, 100_000)]
    b = book(*low, (0.032, 100_000))
    scan = mode_a_scan(b, cfg)
    assert scan["base_bucket"] == 32 and scan["base_trigger"] == "cum"
    assert scan["target_rate"] is None and scan["path"] is None
    assert "上限" in scan["reason"]
    assert mode_a_target(b, cfg) is None

    at_cap = mode_a_scan(book(*low[:2], (0.031, 190_000), (0.0315, 10_000)), cfg)
    assert at_cap["base_bucket"] == 31 and at_cap["path"] == "direct"
    assert wall_front_rate(at_cap["target_rate"], cfg) == pytest.approx(0.030)


def test_ust_single_bucket_with_cumulative_below_600k_goes_to_stage2():
    scan = mode_a_scan(book((0.029, 40_000), (0.030, 550_000), (0.032, 100_000)), cfg_of("UST"))
    assert scan["base_bucket"] == 30 and scan["base_trigger"] == "single"
    assert scan["base_amount"] == 550_000 and scan["base_cum_amount"] == 590_000
    assert scan["path"] == "normal" and scan["start_bucket"] == 31
    assert scan["target_rate"] == pytest.approx(0.032)


def test_single_bucket_reaching_cumulative_threshold_with_earlier_asks():
    cfg = cfg_of("UST")
    scan = mode_a_scan(book((0.029, 50_000), (0.030, 550_000), (0.032, 100_000)), cfg)
    assert scan["base_bucket"] == 30 and scan["base_trigger"] == "cum"
    assert scan["base_cum_amount"] == 600_000
    assert scan["path"] == "direct" and scan["target_rate"] == pytest.approx(0.030)

    below = mode_a_scan(book((0.029, 49_999), (0.030, 550_000), (0.032, 100_000)), cfg)
    assert below["base_bucket"] == 30
    assert below["base_trigger"] == "single" and below["path"] == "normal"
    assert below["target_rate"] == pytest.approx(0.032)

    # USD 单桶 800,000 >= 50 万基础墙,且累计恰好 800,000,同时满足累计条件
    usd = mode_a_scan(book((0.030, 800_000), (0.032, 100_000)), cfg_of("USD"))
    assert usd["base_bucket"] == 30 and usd["base_trigger"] == "cum"
    assert usd["path"] == "direct" and usd["target_rate"] == pytest.approx(0.030)
    assert "累计卖盘达 600,000 直接插队" in usd["reason"]


@currencies
@pytest.mark.parametrize("amount", [1_000_000, 2_000_000])
def test_single_bucket_direct_wall_unchanged(currency, amount):
    scan = mode_a_scan(book((0.028, 100_000), (0.030, amount), (0.032, 100_000)), cfg_of(currency))
    assert scan["base_bucket"] == 30 and scan["base_trigger"] == "single"
    assert scan["path"] == "direct" and scan["target_rate"] == pytest.approx(0.030)
    assert scan["cum_at_target"] == amount and scan["reason"] == "巨型墙直接插队"


@currencies
def test_below_floor_fill_still_requires_single_bucket_over_1_5m(currency):
    cfg = cfg_of(currency)
    big = book((0.024, 1_500_001), (0.026, 60_000))
    scan = mode_a_scan(big, cfg)
    assert scan["path"] == BELOW_FLOOR_FILL_PATH
    assert scan["target_rate"] == pytest.approx(0.024)
    assert wall_front_rate(scan["target_rate"], cfg, allow_below_floor=True) == pytest.approx(0.023)

    equal = mode_a_scan(book((0.024, 1_500_000), (0.026, 60_000)), cfg)
    assert equal["path"] == "normal" and equal["start_bucket"] == 26

    earlier = mode_a_scan(book((0.023, 300_000), (0.024, 1_500_000), (0.026, 60_000)), cfg)
    assert earlier["base_cum_amount"] == pytest.approx(1_800_000)
    assert earlier["path"] == "normal" and earlier["start_bucket"] == 26


@currencies
@pytest.mark.parametrize("disabled", [0, -1])
def test_disable_and_custom_cumulative_threshold(currency, disabled):
    b = small_cum_book(currency)
    disabled_book = book((0.028, 200_000), (0.029, 200_000), (0.030, 200_000), (0.031, 1_000_000))
    off = mode_a_scan(disabled_book, cfg_of(currency, wall_cum_base_amount=disabled))
    assert off["base_bucket"] == 31 and off["target_rate"] == pytest.approx(0.031)

    custom = mode_a_scan(book((0.030, 300_000), (0.031, 300_000)), cfg_of(currency, wall_cum_base_amount=600_000))
    assert custom["base_bucket"] == 31 and custom["path"] == "direct"
    assert "累计卖盘达 600,000 直接插队" in custom["reason"]

    closed = mode_a_scan(b, cfg_of(currency, wall_base_amount=0))
    assert closed["base_bucket"] is None and closed["target_rate"] is None


@currencies
@pytest.mark.parametrize("age_min,expected_replace", [(1, False), (11, True)])
def test_bot_logs_cumulative_and_replaces_existing_offer(currency, age_min, expected_replace, capsys):
    now = time.time() * 1000
    offer = [None] * 16
    offer[0] = 1
    offer[2] = now - age_min * 60_000
    offer[4] = 500.0
    offer[14] = 0.00032
    offer[15] = 120
    credit = [None] * 22
    credit[0] = 99
    credit[2] = 1
    credit[4] = 1000.0
    credit[11] = 0.0003
    credit[12] = 120
    original_credit = copy.deepcopy(credit)
    c = FakeClient(book=small_cum_book(currency), offers=[offer], credits=[credit])
    run_currency(c, currency, cfg_of(currency), dry_run=False, verbose=False)
    out = capsys.readouterr().out
    assert "累计卖盘触发(从最低利率累计至该桶 808,000" in out
    assert "累计卖盘达 600,000 直接插队" in out
    if expected_replace:
        assert c.cancelled == [1]
        rates = [round(float(s["rate"]) * 100, 7) for s in c.submitted]
        assert rates
        assert_scattered(rates, 0.030)
    else:
        assert c.cancelled == []
        assert c.submitted == []
    assert c.credits == [original_credit]
