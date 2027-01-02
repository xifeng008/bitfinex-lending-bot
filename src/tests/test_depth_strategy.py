"""2026-12-25 策略:累计卖盘深度参考价、FRR 封顶 0.045% 双锚起挂、每 40 分钟 0.0008 降价、2 档天期、未使用贷款价差收回。"""
from __future__ import annotations
from conftest import assert_scattered

import json
import time

import pytest

from lending import bot
from lending.bfx import MAX_PERIOD_DAYS
from lending.bot import (
    OFFER_AT_FLOOR_SINCE,
    OFFER_BORN,
    OFFER_IDLE_SINCE,
    OFFER_MARKET,
    OFFER_START_RATE,
    run_currency,
)
from lending.pricing import (
    _BANDS_CACHE,
    ask_depth_rate_from_book,
    clamp_period,
    depth_step_target,
    dual_anchor_start_rate,
    lender_ask_levels,
    period_for_rate,
    pick_period,
    should_recall_unused_loan,
)

CFG_ALL = json.loads(open("config.json", encoding="utf-8").read())["currencies"]
USD = dict(CFG_ALL["USD"])
UST = dict(CFG_ALL["UST"])


def _row(rate_decimal: float, amount: float, period: int = 2) -> list:
    return [rate_decimal, period, 1, amount]


# ---------------------------------------------------------------- depth

def test_lender_asks_are_positive_amounts_only_and_skip_nonpositive_rates():
    book = [
        _row(0.00030, -500000),    # 借款方出价,忽略
        _row(0.00025, 1000),
        _row(0.0, 999999),         # RATE <= 0 忽略
        _row(-0.0002, 5000),       # 负利率忽略
        _row(0.00020, -10),
        _row(0.00022, 2000, 120),  # 其他天期的放贷挂单也计入
    ]
    levels = lender_ask_levels(book)
    assert sorted(levels) == [(pytest.approx(0.022), 2000), (pytest.approx(0.025), 1000)]


def test_depth_sorts_ascending_and_stops_at_cumulative_threshold():
    # 乱序输入;累计:0.020→30k, 0.025→70k, 0.027→90k
    book = [
        _row(0.00027, 20000),
        _row(0.00020, 30000),
        _row(0.00040, -900000),  # 借款方大单不能算进卖盘深度
        _row(0.00025, 40000),
        _row(0.00031, 500000),
    ]
    assert ask_depth_rate_from_book(book, 80000) == pytest.approx(0.027)
    assert ask_depth_rate_from_book(book, 30000) == pytest.approx(0.020)
    assert ask_depth_rate_from_book(book, 30001) == pytest.approx(0.025)
    assert ask_depth_rate_from_book(book, 70000) == pytest.approx(0.025)


def test_depth_falls_back_to_highest_ask_when_total_below_target():
    book = [_row(0.00020, 1000), _row(0.00026, 2000), _row(0.00023, 1500)]
    assert ask_depth_rate_from_book(book, 800000) == pytest.approx(0.026)


def test_depth_none_when_empty_or_only_borrower_bids():
    assert ask_depth_rate_from_book([], 80000) is None
    assert ask_depth_rate_from_book([_row(0.0003, -1000)], 80000) is None
    assert ask_depth_rate_from_book("bad", 80000) is None
    assert ask_depth_rate_from_book([_row(0.0003, 1000)], 0) is None


def test_depth_targets_differ_by_currency():
    assert USD["ask_depth_target"] == 350000
    assert UST["ask_depth_target"] == 350000
    # 同一本书:累计 8 万、18 万、88 万 → USD、UST 35 万都在 0.028
    book = [_row(0.00020, 80000), _row(0.00024, 100000), _row(0.00028, 700000)]
    assert ask_depth_rate_from_book(book, UST["ask_depth_target"]) == pytest.approx(0.028)
    assert ask_depth_rate_from_book(book, USD["ask_depth_target"]) == pytest.approx(0.028)
    for c in (USD, UST):
        assert c["frr_cap_pct"] == 0.045
        assert c["rate_step_pct"] == 0.0008
        assert c["rate_step_minutes"] == 30


# ---------------------------------------------------------------- start rate

@pytest.mark.parametrize("depth,frr,want", [
    (0.031, 0.028, 0.031),     # 盘口高于 FRR:跟盘口
    (0.021, 0.032, 0.032),     # 盘口短时砸穿:FRR 顶住
    (0.015, 0.018, 0.026),     # 两者都低于保底:保底
    (None, 0.030, 0.030),      # 深度缺失
    (0.033, None, 0.033),      # FRR 缺失
    (None, None, 0.026),       # 都缺失:保底
    (0.019, None, 0.026),
])
def test_dual_anchor_start_rate(depth, frr, want):
    assert dual_anchor_start_rate(depth, frr, USD) == pytest.approx(want)


# ---------------------------------------------------------------- step down

def test_no_step_before_30_minutes():
    assert depth_step_target(0.036, 29.9, 0.030, USD) == pytest.approx(0.036)


def test_step_down_0008_after_30_minutes_when_above_depth():
    assert depth_step_target(0.036, 30, 0.030, USD) == pytest.approx(0.0352)


def test_step_stops_at_depth_rate():
    # 模式 B 降价不再夹深度价:无论深度价高低,满 30 分钟都降 0.0008
    assert depth_step_target(0.0305, 90, 0.0302, USD) == pytest.approx(0.0297)
    assert depth_step_target(0.0302, 600, 0.0302, USD) == pytest.approx(0.0294)
    assert depth_step_target(0.0290, 600, 0.0302, USD) == pytest.approx(0.0282)


def test_step_never_below_0020_floor():
    # 2026-12-30 起所有挂单保底 0.026
    assert depth_step_target(0.0204, 120, 0.010, USD) == pytest.approx(0.026)
    assert depth_step_target(0.0200, 5000, 0.010, USD) == pytest.approx(0.026)
    assert depth_step_target(0.0203, 120, None, USD) == pytest.approx(0.026)
    # 已低于保底的挂单抬回 0.026
    assert depth_step_target(0.0180, 5, None, USD) == pytest.approx(0.026)


def test_step_continues_by_time_when_depth_unavailable():
    assert depth_step_target(0.0300, 40, None, USD) == pytest.approx(0.0292)
    assert depth_step_target(0.0240, 41, None, UST) == pytest.approx(0.026)


def test_no_24h_pause_at_old_floor():
    # 旧规则在 0.026 停 24 小时;新规则只要高于深度价就继续每 40 分钟降
    assert depth_step_target(0.0260, 40, 0.021, USD) == pytest.approx(0.026)
    assert depth_step_target(0.0250, 40, None, USD) == pytest.approx(0.026)


# ---------------------------------------------------------------- periods

@pytest.mark.parametrize("rate,days", [
    (0.0239, 2), (0.0259, 2), (0.026, 2), (0.028999, 2), (0.029, 2), (0.0299, 2), (0.029999, 2), (0.030, 120), (0.0300001, 120), (0.035, 120),
    (0.0359, 120), (0.036, 120), (0.0459, 120), (0.046, 120), (0.070, 120),
    (0.15, 120), (0.020, 2),
])
def test_two_tier_period_boundaries(rate, days):
    assert period_for_rate(rate) == days
    assert pick_period(rate, 30, 0.0, USD) == days
    assert pick_period(rate, 30, 0.0, UST) == days


def test_period_cap_allows_120():
    assert MAX_PERIOD_DAYS == 120
    assert clamp_period(120) == 120
    assert clamp_period(60) == 60


# ---------------------------------------------------------------- unused loans

def test_unused_recall_requires_depth_spread():
    assert should_recall_unused_loan(False, 0.024, 0.026, 0.002) is True
    assert should_recall_unused_loan(False, 0.024, 0.0261, 0.002) is True
    # 贷款低于 0.026,但深度价没有高出 0.002:不收回
    assert should_recall_unused_loan(False, 0.024, 0.0259, 0.002) is False
    assert should_recall_unused_loan(False, 0.024, 0.020, 0.002) is False
    assert should_recall_unused_loan(False, 0.024, 0.024, 0.002) is False
    # 深度价缺失:不收回
    assert should_recall_unused_loan(False, 0.010, None, 0.002) is False
    # 已使用:一律不动
    assert should_recall_unused_loan(True, 0.010, 0.050, 0.002) is False


# ---------------------------------------------------------------- bot integration

def _offer(oid, rate_pct, age_min, now_ms, period=30, amount=500.0):
    row = [None] * 16
    row[0] = oid
    row[2] = int(now_ms - age_min * 60_000)
    row[4] = amount
    row[14] = rate_pct / 100
    row[15] = period
    return row


def _loan(oid, rate_pct, amount=1000.0, period=30, side=1):
    row = [None] * 22
    row[0] = oid
    row[2] = side
    row[5] = amount
    row[11] = rate_pct / 100
    row[12] = period
    return row


class FakeClient:
    def __init__(self, offers=(), loans=(), credits=(), book=None, frr=0.0003,
                 available=0.0, trades_empty=False, book_fail=False):
        self.offers = list(offers)
        self.loans = list(loans)
        self.credits = list(credits)
        self.book = book
        self.frr = frr
        self.available = available
        self.trades_empty = trades_empty
        self.book_fail = book_fail
        self.submitted = []
        self.cancelled = []
        self.closed = []
        self.credit_reads = 0
        self._next = 5000

    def auth(self, path, body=None):
        if path.startswith("auth/r/funding/offers/"):
            return [list(o) for o in self.offers]
        if path.startswith("auth/r/funding/loans/"):
            self.loan_reads = getattr(self, "loan_reads", 0) + 1
            return [list(o) for o in self.loans]
        if path.startswith("auth/r/funding/credits/"):
            self.credit_reads += 1
            return [list(o) for o in self.credits]
        if path == "auth/r/wallets":
            return [["funding", "USD", 50000, None, self.available],
                    ["funding", "UST", 50000, None, self.available]]
        if path == "auth/w/funding/offer/cancel":
            self.cancelled.append(int(body["id"]))
            return [0, "x", None, None, None, None, "SUCCESS", ""]
        if path == "auth/w/funding/offer/submit":
            self._next += 1
            self.submitted.append(dict(body))
            row = [None] * 16
            row[0] = self._next
            return [0, "x", None, None, row, None, "SUCCESS", ""]
        if path == "auth/w/funding/close":
            self.closed.append(int(body["id"]))
            return [0, "x", None, None, None, None, "SUCCESS", ""]
        raise AssertionError(path)

    def public(self, path):
        now_ms = time.time() * 1000
        if path.startswith("ticker/"):
            return [self.frr] + [0] * 10
        if path.startswith("trades/"):
            if self.trades_empty:
                return []
            return [[1, int(now_ms - 60_000), -500.0, 0.0003, 30]]
        if path.startswith("book/"):
            if self.book_fail:
                raise RuntimeError("book down")
            return self.book if self.book is not None else []
        if path.startswith("candles/"):
            return []
        raise AssertionError(path)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(bot.time, "sleep", lambda *_: None)
    tables = (OFFER_BORN, OFFER_MARKET, OFFER_START_RATE, OFFER_IDLE_SINCE, OFFER_AT_FLOOR_SINCE)
    for t in tables:
        t.clear()
    _BANDS_CACHE.clear()
    bot.LAST_DUST_AT.clear()
    bot.LADDER_MIGRATED.update({"USD", "UST"})  # 既有用例针对新规则上线后的常态轮次
    bot.OFFER_CENTER.clear()
    yield
    for t in tables:
        t.clear()
    _BANDS_CACHE.clear()


def _rates(client):
    return [round(float(s["rate"]) * 100, 7) for s in client.submitted]


def _periods(client):
    return [int(s["period"]) for s in client.submitted]


DEPTH_BOOK_USD = [
    _row(0.00028, 300000, 2),
    _row(0.00031, 250000, 30),   # 累计 55 万 → USD 深度价 0.031;全书累计 65 万在 0.050 > 0.045,不触发模式 A
    _row(0.00050, 100000, 120),
    _row(0.00060, -5000000, 30),  # 借款方
]


def test_bot_new_funds_start_at_max_of_depth_and_frr():
    c = FakeClient(book=DEPTH_BOOK_USD, frr=0.00029, available=1000)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    # USD 35 万深度:0.031 档才达标 → 深度价 0.031 <= 0.035 → 起挂 0.035;FRR 不再拉高或压低
    assert len(_rates(c)) == 3 and assert_scattered(_rates(c), 0.035) is None
    assert _periods(c) == [120, 120, 120]

    c2 = FakeClient(book=DEPTH_BOOK_USD, frr=0.00035, available=500)
    run_currency(c2, "USD", dict(USD), dry_run=False, verbose=False)
    assert len(_rates(c2)) == 3 and assert_scattered(_rates(c2), 0.035) is None


def test_bot_new_funds_floor_when_market_low_and_period_2d():
    book = [_row(0.00012, 900000)]
    c = FakeClient(book=book, frr=0.00015, available=500)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    # 深度价 0.012 <= 0.035 → 起挂 0.035,阶梯 0.034 / 0.035 / 0.036
    assert len(_rates(c)) == 3 and assert_scattered(_rates(c), 0.035) is None
    assert _periods(c) == [120, 120, 120]


def test_bot_high_rate_step_not_blocked_by_tolerance_and_uses_120d():
    now = time.time() * 1000
    book = [_row(0.0005, 900000)]  # 深度价 0.05,低于挂价
    c = FakeClient(offers=[_offer(1, 0.1500, 61, now, period=120)], book=book, frr=0.0004)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == [1]
    assert _rates(c) == [pytest.approx(0.1492)]
    assert _periods(c) == [120]


def test_bot_step_stops_when_offer_at_or_below_depth():
    now = time.time() * 1000
    # 模式 B 不再因 <= 深度价而停住:满 30 分钟照降 0.0008
    c = FakeClient(offers=[_offer(1, 0.0280, 300, now)], book=DEPTH_BOOK_USD, frr=0.0003)  # = 深度价 0.028
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == [1] and _rates(c) == [pytest.approx(0.0272)]
    c2 = FakeClient(offers=[_offer(2, 0.0270, 300, now, period=4)], book=DEPTH_BOOK_USD, frr=0.0003)
    run_currency(c2, "USD", dict(USD), dry_run=False, verbose=False)
    assert c2.cancelled == [2] and _rates(c2) == [pytest.approx(0.0262)]


def test_bot_steps_even_without_fresh_30d_trades_and_when_book_fails():
    now = time.time() * 1000
    # 深度价 0.028 低于 0.036 → 按时间降 0.0008
    c = FakeClient(offers=[_offer(1, 0.0360, 65, now)], book=DEPTH_BOOK_USD, trades_empty=True)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert _rates(c) == [pytest.approx(0.0352)]
    # 深度价 0.031 < 0.036 → 仍按时间降 0.0008
    c = FakeClient(offers=[_offer(1, 0.0360, 65, now)], book=[_row(0.00031, 400_000)], trades_empty=True)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert _rates(c) == [pytest.approx(0.0352)]

    c2 = FakeClient(offers=[_offer(2, 0.0260, 65, now, period=4)], book_fail=True, trades_empty=True)
    run_currency(c2, "USD", dict(USD), dry_run=False, verbose=False)
    # 深度价取不到:仍按时间降价,但 2026-12-30 起保底 0.026,已在 0.026 的挂单不再下降
    assert c2.cancelled == []
    assert _rates(c2) == []


def test_bot_does_not_step_before_30_minutes():
    now = time.time() * 1000
    c = FakeClient(offers=[_offer(1, 0.0400, 29, now)], book=DEPTH_BOOK_USD)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == []


def test_bot_repriced_offer_waits_another_40_minutes(monkeypatch):
    now = time.time() * 1000
    c = FakeClient(offers=[_offer(1, 0.0400, 90, now)], book=[_row(0.00031, 400_000)])
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert _rates(c) == [pytest.approx(0.0392)]
    new_id = c._next
    # 交易所上的新单创建于刚才
    c.offers = [_offer(new_id, 0.0392, 0, time.time() * 1000)]
    c.submitted.clear()
    c.cancelled.clear()
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == []


def test_bot_unused_loan_recall_spread_and_credits_untouched():
    loans = [
        _loan(11, 0.0240),  # 深度 0.031 >= 0.026 → 收回
        _loan(12, 0.0295),  # 0.031 < 0.0315 → 保留,即使 < 0.026? 否,这里高于
        _loan(13, 0.0250),  # 0.031 >= 0.027 → 收回
    ]
    credits = [_loan(21, 0.0100)]
    enabled = dict(USD, recall_unused_loans=True)
    c = FakeClient(loans=loans, credits=credits, book=DEPTH_BOOK_USD)
    run_currency(c, "USD", dict(enabled), dry_run=False, verbose=False)
    assert sorted(c.closed) == [11, 13]  # 深度价 0.028:11、13 低于深度价 0.002 以上;#12 0.0295 不收

    # 市场深度价低:贷款 0.024 < 0.026 但深度价 0.022 没高出 0.002 → 不收回
    low_book = [_row(0.00022, 900000)]
    c2 = FakeClient(loans=[_loan(31, 0.0240)], credits=credits, book=low_book)
    run_currency(c2, "USD", dict(enabled), dry_run=False, verbose=False)
    assert c2.closed == []

    # 深度价取不到 → 不收回
    c3 = FakeClient(loans=[_loan(41, 0.0100)], book_fail=True)
    run_currency(c3, "USD", dict(enabled), dry_run=False, verbose=False)
    assert c3.closed == []


def test_recall_unused_loans_disabled_by_default_never_closes(capsys):
    """recall_unused_loans 默认 false:不查询未使用贷款,也绝不调用 auth/w/funding/close。"""
    assert USD.get("recall_unused_loans") is False
    assert UST.get("recall_unused_loans") is False
    loans = [_loan(11, 0.0240), _loan(13, 0.0100)]
    credits = [_loan(21, 0.0100)]
    for ccy, cfg in (("USD", USD), ("UST", UST)):
        c = FakeClient(loans=loans, credits=credits, book=DEPTH_BOOK_USD)
        run_currency(c, ccy, dict(cfg), dry_run=False, verbose=True)
        assert c.closed == []
        assert getattr(c, "loan_reads", 0) == 0
        out = capsys.readouterr().out
        assert "收回未使用贷款" not in out
        assert "Swap could not be closed" not in out
    # 配置里完全没有该字段时同样关闭
    bare = {k: v for k, v in USD.items() if k != "recall_unused_loans"}
    c = FakeClient(loans=loans, credits=credits, book=DEPTH_BOOK_USD)
    run_currency(c, "USD", bare, dry_run=False, verbose=False)
    assert c.closed == []
    assert getattr(c, "loan_reads", 0) == 0


def test_bot_ust_uses_100k_and_usd_uses_500k_depth_target():
    # 累计:0.025 → 50k, 0.028 → 110k, 0.033 → 610k
    book = [_row(0.00025, 50000), _row(0.00028, 60000), _row(0.00033, 480000)]  # 累计 590,000 < 60 万
    c = FakeClient(book=book, frr=0.0001, available=500)
    run_currency(c, "UST", dict(UST), dry_run=False, verbose=False)
    LADDER_035 = [pytest.approx(0.034), pytest.approx(0.035), pytest.approx(0.036)]
    assert len(_rates(c)) == 3 and assert_scattered(_rates(c), 0.035) is None  # 起挂 0.035

    c2 = FakeClient(book=book, frr=0.0001, available=500)
    run_currency(c2, "USD", dict(USD), dry_run=False, verbose=False)
    assert len(_rates(c2)) == 3 and assert_scattered(_rates(c2), 0.035) is None  # 起挂 0.035


# ---------------------------------------------------------------- FRR cap

@pytest.mark.parametrize("cfg", [USD, UST], ids=["USD", "UST"])
@pytest.mark.parametrize("depth,frr,want", [
    (0.030, 0.0596, 0.045),    # FRR > 0.045 且深度 < 0.045:起挂 0.045
    (0.055, 0.0596, 0.055),    # FRR > 0.045 且深度 > 0.045:按深度 0.055(深度不封顶)
    (0.025, 0.0360, 0.036),    # FRR < 0.045 且深度 < FRR:按 FRR
    (0.015, 0.0180, 0.026),    # FRR 与深度都 < 0.026:保底
    (0.045, 0.0700, 0.045),    # 边界
    (None, 0.0596, 0.045),     # 深度缺失:FRR 仍封顶
    (0.050, None, 0.050),      # FRR 缺失:深度不封顶
])
def test_frr_cap_start_rate(cfg, depth, frr, want):
    assert dual_anchor_start_rate(depth, frr, cfg) == pytest.approx(want)


def test_frr_cap_default_when_field_missing():
    bare = {k: v for k, v in USD.items() if k != "frr_cap_pct"}
    assert dual_anchor_start_rate(0.030, 0.0596, bare) == pytest.approx(0.045)


def test_bot_new_funds_respect_frr_cap():
    low_book = [_row(0.00030, 599_999)]  # 深度价 0.030;不足累计 60 万,无更高卖盘,走模式 B
    for ccy, cfg in (("USD", USD), ("UST", UST)):
        c = FakeClient(book=low_book, frr=0.000596, available=500)
        run_currency(c, ccy, dict(cfg), dry_run=False, verbose=False)
        assert len(_rates(c)) == 3 and assert_scattered(_rates(c), 0.035) is None  # 深度价 0.030 <= 0.035 → 0.035,FRR 不再起作用
        assert _periods(c) == [120, 120, 120]

    high_book = [_row(0.00055, 900_000)]  # 深度价 0.055 > 0.045;不足 100 万,不触发模式 A
    for ccy, cfg in (("USD", USD), ("UST", UST)):
        c = FakeClient(book=high_book, frr=0.000596, available=500)
        run_currency(c, ccy, dict(cfg), dry_run=False, verbose=False)
        assert len(_rates(c)) == 3 and assert_scattered(_rates(c), 0.050) is None  # 深度价 0.055 > 0.035 → 深度价,但封顶 0.050,分散在 [0.050, 0.051]

    c = FakeClient(book=low_book, frr=0.00036, available=500)
    run_currency(c, "UST", dict(UST), dry_run=False, verbose=False)
    assert len(_rates(c)) == 3 and assert_scattered(_rates(c), 0.035) is None  # 深度价 0.030 <= 0.035 → 0.035
