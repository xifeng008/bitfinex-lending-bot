"""2026-12-26 策略:95% 主仓 + 5% 狙击仓;模式 A 单一利率 150 万大墙插队;模式 B FRR/深度。"""
from __future__ import annotations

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
from lending.pricing import (
    _BANDS_CACHE,
    ask_amount_by_rate,
    ask_walls,
    is_wall_front_offer,
    nearest_ask_wall,
    qualifying_wall,
    split_sniper_main,
    wall_front_rate,
)

CFG_ALL = json.loads(open("config.json", encoding="utf-8").read())["currencies"]
USD = dict(CFG_ALL["USD"])
UST = dict(CFG_ALL["UST"])


def _row(rate_pct: float, amount: float, period: int = 2) -> list:
    return [rate_pct / 100, period, 1, amount]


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
    """会真正反映撤单/挂单的假客户端(撤单后资金回到可用余额)。"""

    def __init__(self, offers=(), loans=(), credits=(), book=None, frr=0.0003, available=0.0):
        self.offers = [list(o) for o in offers]
        self.loans = list(loans)
        self.credits = list(credits)
        self.book = book if book is not None else []
        self.frr = frr
        self.available = available
        self.submitted = []
        self.cancelled = []
        self.closed = []
        self.book_paths = []
        self._next = 9000

    def auth(self, path, body=None):
        if path.startswith("auth/r/funding/offers/"):
            return [list(o) for o in self.offers]
        if path.startswith("auth/r/funding/loans/"):
            return [list(o) for o in self.loans]
        if path.startswith("auth/r/funding/credits/"):
            return [list(o) for o in self.credits]
        if path == "auth/r/wallets":
            return [["funding", "USD", 0, None, self.available],
                    ["funding", "UST", 0, None, self.available]]
        if path == "auth/w/funding/offer/cancel":
            oid = int(body["id"])
            self.cancelled.append(oid)
            for o in self.offers:
                if int(o[0]) == oid:
                    self.available += abs(float(o[4]))
            self.offers = [o for o in self.offers if int(o[0]) != oid]
            return [0, "x", None, None, None, None, "SUCCESS", ""]
        if path == "auth/w/funding/offer/submit":
            self._next += 1
            self.submitted.append(dict(body))
            row = [None] * 16
            row[0] = self._next
            row[2] = int(time.time() * 1000)
            row[4] = float(body["amount"])
            row[14] = float(body["rate"])
            row[15] = int(body["period"])
            self.offers.append(row)
            self.available -= float(body["amount"])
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
            return [[1, int(now_ms - 60_000), -500.0, 0.0003, 30]]
        if path.startswith("book/"):
            self.book_paths.append(path)
            return self.book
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
    yield
    for t in tables:
        t.clear()
    _BANDS_CACHE.clear()


def _submitted(client):
    return [(round(float(s["amount"]), 2), round(float(s["rate"]) * 100, 7), int(s["period"]))
            for s in client.submitted]


def _rates(client):
    return [round(float(s["rate"]) * 100, 7) for s in client.submitted]


# 合格大墙:USD 0.028% 处 4,898,971(实盘形态:同一利率多个天期)
USD_WALL_BOOK = [
    _row(0.0200, 100_000, 2),
    _row(0.0240, 50_000, 2),
    _row(0.0280, 4_805_926, 120),
    _row(0.0280, 30_757, 2),
    _row(0.0280, 59_467, 7),
    _row(0.0300, 134_450, 2),
]


# ---------------------------------------------------------------- config

def test_config_has_wall_and_sniper_params():
    for c in (USD, UST):
        assert c["sniper_pct"] == 0.05
        assert c["wall_threshold_amount"] == 1500000
        assert c["wall_undercut_pct"] == 0.0001
        assert c["recall_unused_loans"] is False


def test_book_fetch_uses_250_levels():
    c = FakeClient(book=USD_WALL_BOOK, available=0)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert "book/fUSD/P0?len=250" in c.book_paths  # 深度/大墙用的订单簿取 250 档


# ---------------------------------------------------------------- wall detection

def test_single_rate_aggregates_across_periods():
    book = [
        _row(0.0300, 600_000, 2),
        _row(0.0300, 500_000, 30),
        _row(0.0300, 450_000, 120),  # 同一利率合计 1,550,000 > 150 万 → 大墙
    ]
    agg = ask_amount_by_rate(book)
    assert agg[0.03] == pytest.approx(1_550_000)
    wall = qualifying_wall(book, USD)
    assert wall is not None and wall[0] == pytest.approx(0.03)
    assert wall[1] == pytest.approx(1_550_000)


def test_does_not_accumulate_across_different_rates():
    book = [
        _row(0.0300, 800_000),
        _row(0.0301, 800_000),
        _row(0.0302, 800_000),  # 相邻利率合计 240 万,但没有任何单一利率 > 150 万
    ]
    assert ask_walls(book, 1_500_000) == []
    assert nearest_ask_wall(book, USD) is None
    assert qualifying_wall(book, USD) is None


def test_threshold_is_strictly_greater_than_1_5m():
    assert qualifying_wall([_row(0.03, 1_500_000)], USD) is None
    assert qualifying_wall([_row(0.03, 1_500_000.01)], USD) is not None


def test_borrower_bids_and_bad_rows_ignored():
    book = [_row(0.03, -5_000_000), [0.0, 2, 1, 9_000_000], ["x"], None]
    assert qualifying_wall(book, USD) is None
    assert qualifying_wall("bad", USD) is None


def test_multiple_walls_pick_nearest_lowest_rate():
    book = [
        _row(0.0500, 3_000_000),
        _row(0.0280, 2_000_000, 120),
        _row(0.0280, 1_000_000, 2),   # 0.028 合计 300 万
        _row(0.0400, 1_600_000),
        _row(0.0250, 1_400_000),      # 不足 150 万,不是墙
    ]
    walls = ask_walls(book, 1_500_000)
    assert [round(r, 4) for r, _ in walls] == [0.028, 0.04, 0.05]
    wall = qualifying_wall(book, USD)
    assert wall[0] == pytest.approx(0.028)
    assert wall_front_rate(wall[0], USD) == pytest.approx(0.0279)


def test_nearest_wall_below_floor_falls_back_to_mode_b_even_if_higher_wall_exists():
    book = [
        _row(0.0140, 6_700_000),   # 最近的大墙低于 0.020
        _row(0.0300, 2_000_000),   # 更高处还有大墙,也不用
    ]
    assert nearest_ask_wall(book, USD)[0] == pytest.approx(0.014)
    assert qualifying_wall(book, USD) is None
    # 原本在 0.0299 墙前的挂单也不再锁定
    assert is_wall_front_offer(0.0299, book, USD) is False


def test_wall_front_rate_floor():
    assert wall_front_rate(0.0280, USD) == pytest.approx(0.0279)
    assert wall_front_rate(0.02005, USD) == pytest.approx(0.020)
    assert wall_front_rate(0.0200, USD) == pytest.approx(0.020)


# ---------------------------------------------------------------- new offers

CAPITAL_CREDITS = [_loan(1, 0.03, amount=100_000)]  # 总资金约 10 万+,狙击额度约 5,000+


NO_WALL_BOOK = [_row(0.0250, 60_000), _row(0.0280, 600_000), _row(0.0330, 800_000)]


def test_no_wall_all_funds_use_mode_b():
    for ccy, cfg in (("USD", USD), ("UST", UST)):
        c = FakeClient(book=NO_WALL_BOOK, frr=0.00036, available=2000, credits=CAPITAL_CREDITS)
        run_currency(c, ccy, dict(cfg), dry_run=False, verbose=False)
        rates = _rates(c)
        assert len(rates) == 4
        # 模式 B 起挂 = max(min(FRR 0.036, 0.045), 深度, 0.020)
        assert len(set(rates)) == 1 and rates[0] >= 0.036 - 1e-9


def test_qualifying_wall_main_places_in_front_and_sniper_uses_mode_b():
    # 总资金 = 100,000 + 3,000 = 103,000 → 狙击额度 5,150;可用 3,000 → 狙击 3,000? 不超过可用
    c = FakeClient(book=USD_WALL_BOOK, frr=0.00036, available=3000, credits=CAPITAL_CREDITS)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    subs = _submitted(c)
    sniper = [s for s in subs if s[1] != pytest.approx(0.0279)]
    main = [s for s in subs if s[1] == pytest.approx(0.0279)]
    assert sum(s[0] for s in sniper) == pytest.approx(3000)  # 额度 5,150 > 可用,全部狙击
    assert main == []
    assert all(s[1] == pytest.approx(0.036) for s in sniper)  # 模式 B:FRR 0.036 > 深度


def test_split_when_available_exceeds_sniper_quota():
    # 总资金 = 20,000 + 10,000 = 30,000 → 额度 1,500;可用 10,000 → 狙击 1,500 模式 B,主仓 8,500 墙前
    c = FakeClient(book=USD_WALL_BOOK, frr=0.00036, available=10_000,
                   credits=[_loan(1, 0.03, amount=20_000)])
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    subs = _submitted(c)
    sniper_amt = sum(a for a, r, _ in subs if r != pytest.approx(0.0279))
    main_amt = sum(a for a, r, _ in subs if r == pytest.approx(0.0279))
    assert sniper_amt == pytest.approx(1500)
    assert main_amt == pytest.approx(8500)
    assert all(r == pytest.approx(0.036) for a, r, _ in subs if r != pytest.approx(0.0279))
    assert all(p == 4 for a, r, p in subs if r == pytest.approx(0.0279))  # 0.0279 → 4 天


def test_existing_non_wall_offers_fill_sniper_quota():
    now = time.time() * 1000
    # 额度 1,500;已有非墙前挂单 1,200 → 剩余 300;可用 2,000 → 狙击 300,主仓 1,700
    c = FakeClient(offers=[_offer(7, 0.0400, 5, now, amount=1200)], book=USD_WALL_BOOK,
                   frr=0.00036, available=2000, credits=[_loan(1, 0.03, amount=26_800)])
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    subs = _submitted(c)
    assert sum(a for a, r, _ in subs if r != pytest.approx(0.0279)) == pytest.approx(300)
    assert sum(a for a, r, _ in subs if r == pytest.approx(0.0279)) == pytest.approx(1700)


def test_existing_wall_front_offers_do_not_fill_sniper_quota():
    now = time.time() * 1000
    # 已有 1,200 在墙前 0.0279,不算狙击仓占用;额度 1,500 → 狙击 1,500
    c = FakeClient(offers=[_offer(7, 0.0279, 5, now, period=4, amount=1200)], book=USD_WALL_BOOK,
                   frr=0.00036, available=2000, credits=[_loan(1, 0.03, amount=26_800)])
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    subs = _submitted(c)
    assert sum(a for a, r, _ in subs if r != pytest.approx(0.0279)) == pytest.approx(1500)
    assert sum(a for a, r, _ in subs if r == pytest.approx(0.0279)) == pytest.approx(500)


def test_sniper_quota_filled_all_new_funds_go_mode_a():
    now = time.time() * 1000
    c = FakeClient(offers=[_offer(7, 0.0400, 5, now, amount=1600)], book=USD_WALL_BOOK,
                   frr=0.00036, available=1000, credits=[_loan(1, 0.03, amount=27_400)])
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert _rates(c) == [pytest.approx(0.0279)] * 2


def test_small_sniper_remainder_not_stranded():
    # 剩余狙击额度 < 150 → 不拆,全部主仓模式 A
    assert split_sniper_main(1000, 30_000, 1400, USD) == (0.0, 1000)
    # 主仓剩余 < 150 → 并入狙击,全部模式 B
    s, m = split_sniper_main(1000, 30_000, 600, USD)
    assert (s, m) == (1000, 0.0)
    # 正常拆分
    assert split_sniper_main(1000, 30_000, 1000, USD) == (500, 500)
    # 可用本身小于额度
    assert split_sniper_main(400, 30_000, 0, USD) == (400, 0.0)


def test_nearest_wall_below_floor_new_funds_use_mode_b():
    book = [_row(0.0140, 6_700_000), _row(0.0300, 2_000_000)]
    c = FakeClient(book=book, frr=0.00036, available=1000, credits=CAPITAL_CREDITS)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    rates = _rates(c)
    assert rates and all(r == pytest.approx(0.036) for r in rates)


def test_wall_below_start_rate_still_front_runs_for_main():
    # 模式 A 不要求墙高于模式 B 起挂价:主仓就是挂墙前
    c = FakeClient(book=USD_WALL_BOOK, frr=0.0005, available=1000)
    run_currency(c, "UST", dict(UST), dry_run=False, verbose=False)
    # 总资金 1,000,额度 50 < 150 → 狙击不拆,全部墙前
    assert _rates(c) == [pytest.approx(0.0279)] * 2


# ---------------------------------------------------------------- existing offers

def test_wall_front_offer_does_not_step_down_while_wall_persists():
    now = time.time() * 1000
    c = FakeClient(offers=[_offer(1, 0.0279, 600, now, period=4)], book=USD_WALL_BOOK, frr=0.00036)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == []
    assert c.submitted == []


def test_wall_front_offer_steps_down_once_wall_disappears():
    now = time.time() * 1000
    gone = [_row(0.0200, 100_000), _row(0.0240, 50_000), _row(0.0280, 1_200_000), _row(0.0300, 134_450)]
    c = FakeClient(offers=[_offer(1, 0.0279, 45, now, period=4)], book=gone, frr=0.00036)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    # 墙消失 → 回到模式 B;但 0.0279 已不高于深度价 0.028,按模式 B 规则停住排队
    assert c.cancelled == []
    assert c.submitted == []


def test_wall_front_offer_steps_down_after_wall_gone_when_above_depth():
    now = time.time() * 1000
    # 墙缩到 150 万以内,且深度价低于挂单价
    gone = [_row(0.0200, 600_000), _row(0.0280, 1_500_000)]
    c = FakeClient(offers=[_offer(1, 0.0279, 45, now, period=4)], book=gone, frr=0.00036)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == [1]
    assert _rates(c) == [pytest.approx(0.0271)]


def test_wall_front_offer_under_40_minutes_not_stepped_after_wall_gone():
    now = time.time() * 1000
    gone = [_row(0.0200, 600_000), _row(0.0280, 1_000_000)]
    c = FakeClient(offers=[_offer(1, 0.0279, 20, now, period=4)], book=gone, frr=0.00036)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == []


def test_non_wall_offer_still_steps_down_while_wall_exists():
    now = time.time() * 1000
    # 狙击仓/模式 B 挂单 0.036,挂满 40 分钟 → 正常降 0.0008,即使大墙存在
    c = FakeClient(offers=[_offer(1, 0.0360, 41, now)], book=USD_WALL_BOOK, frr=0.00036)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == [1]
    assert _rates(c) == [pytest.approx(0.0352)]


def test_offer_in_front_of_farther_wall_holds_while_that_wall_persists():
    now = time.time() * 1000
    book = USD_WALL_BOOK + [_row(0.0350, 2_000_000)]
    c = FakeClient(offers=[_offer(1, 0.0349, 300, now, period=30)], book=book, frr=0.00036)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == []


def test_wall_shrunk_to_exactly_threshold_releases_offer():
    now = time.time() * 1000
    book = [_row(0.0200, 600_000), _row(0.0280, 1_500_000)]
    assert is_wall_front_offer(0.0279, book, USD) is False
    c = FakeClient(offers=[_offer(1, 0.0279, 80, now, period=4)], book=book)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == [1]


def test_floor_clamped_wall_front_offer_recognized():
    book = [_row(0.02005, 2_000_000)]
    assert wall_front_rate(0.02005, USD) == pytest.approx(0.020)
    assert is_wall_front_offer(0.0200, book, USD) is True


def test_loans_and_credits_never_touched_with_wall():
    c = FakeClient(book=USD_WALL_BOOK, loans=[_loan(11, 0.01)], credits=[_loan(21, 0.01, amount=50_000)],
                   available=1000)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.closed == []
