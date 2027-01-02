"""2026-12-26 策略:100% 主仓(狙击仓已取消);模式 A 升级版(0.001% 分桶、两阶段 + 真空区);模式 B FRR/深度。"""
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
from lending.pricing import (
    _BANDS_CACHE,
    ask_bucket_amounts,
    is_wall_front_offer,
    mode_a_scan,
    mode_a_target,
    split_sniper_main,
    wall_bucket_key,
    wall_bucket_rate,
    wall_front_rate,
    wall_hold_max_minutes,
    wall_hold_timed_out,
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
        self.book_p3 = None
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
            if "/P3" in path and self.book_p3 is not None:
                return self.book_p3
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
    bot.LADDER_MIGRATED.update({"USD", "UST"})  # 既有用例针对新规则上线后的常态轮次
    bot.OFFER_CENTER.clear()
    bot.DEAD_WALL_FRONT.clear()
    yield
    for t in tables:
        t.clear()
    _BANDS_CACHE.clear()
    bot.DEAD_WALL_FRONT.clear()


def _submitted(client):
    return [(round(float(s["amount"]), 2), round(float(s["rate"]) * 100, 7), int(s["period"]))
            for s in client.submitted]


def _rates(client):
    return [round(float(s["rate"]) * 100, 7) for s in client.submitted]




# ---------------------------------------------------------------- config

def test_config_has_wall_and_sniper_params():
    assert USD["sniper_pct"] == 0.0 and UST["sniper_pct"] == 0.0
    for c in (USD, UST):
        assert c["wall_bucket_step_pct"] == 0.001
        assert c["wall_vacuum_max_amount"] == 20000
        assert c["wall_undercut_pct"] == 0.001
        assert c["recall_unused_loans"] is False
        assert "wall_threshold_amount" not in c
    assert USD["wall_base_amount"] == 800000 and USD["wall_confirm_amount"] == 250000
    assert USD["wall_direct_front_min_amount"] == 1000000 and UST["wall_direct_front_min_amount"] == 1000000
    assert USD["wall_cum_base_amount"] == 800000 and UST["wall_cum_base_amount"] == 800000
    assert UST["wall_base_amount"] == 400000 and UST["wall_confirm_amount"] == 250000


def test_book_fetch_uses_250_levels():
    c = FakeClient(book=USD_THICK, available=0)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert "book/fUSD/P2?len=250" in c.book_paths


# ---------------------------------------------------------------- bucketing

@pytest.mark.parametrize("rate_pct,bucket", [
    (0.0300, 30), (0.0309, 30), (0.03099, 30), (0.0310, 31),
    (0.0200, 20), (0.0199999, 19), (0.0140, 14), (0.0090, 9), (0.0360, 36), (0.0220, 22),
])
def test_bucket_key_boundaries_and_float_safety(rate_pct, bucket):
    # 模拟 API 小数日利率 → lender_ask_levels 乘 100 的路径
    decimal_rate = rate_pct / 100
    assert wall_bucket_key(decimal_rate * 100) == bucket
    assert wall_bucket_key(rate_pct) == bucket


def test_bucket_key_every_thousandth_is_exact():
    for k in range(1, 3000):
        dec = (k / 1000) / 100
        assert wall_bucket_key(dec * 100) == k, k
        assert wall_bucket_rate(k) == pytest.approx(k / 1000, abs=1e-12)


def test_buckets_sum_across_periods_and_fine_rates_within_bucket():
    book = [
        _row(0.0300, 300_000, 2),
        _row(0.0300, 200_000, 120),
        _row(0.0305, 100_000, 30),
        _row(0.03099, 50_000, 7),
        _row(0.0310, 10_000, 2),
        _row(0.0305, -9_000_000, 2),  # 借款方忽略
    ]
    b = ask_bucket_amounts(book)
    assert b[30] == pytest.approx(650_000)
    assert b[31] == pytest.approx(10_000)


# ---------------------------------------------------------------- stage 1

def test_stage1_base_wall_thresholds_differ_by_currency():
    book = [_row(0.0250, 600_000), _row(0.0270, 100_000), _row(0.0280, 99_000)]  # 累计 < 80 万
    ust = mode_a_scan(book, UST)
    assert ust["base_rate"] == pytest.approx(0.025)
    # UST: 从 0.026 起向上扫,0.027 100k >= 50k → 目标 0.027
    assert ust["target_rate"] == pytest.approx(0.027) and ust["path"] == "normal"
    usd = mode_a_scan(book, USD)
    assert usd["base_bucket"] is None  # 没有任何桶 >= 80 万
    assert mode_a_target(book, USD) is None


def test_stage1_base_wall_inclusive_threshold():
    assert mode_a_scan([_row(0.0250, 400_000)], UST)["base_rate"] == pytest.approx(0.025)
    assert mode_a_scan([_row(0.0250, 399_999)], UST)["base_bucket"] is None
    assert mode_a_scan([_row(0.0250, 800_000)], USD)["base_rate"] == pytest.approx(0.025)
    assert mode_a_scan([_row(0.0250, 799_999)], USD)["base_bucket"] is None


def test_no_base_wall_falls_back_to_mode_b():
    book = [_row(0.0220, 100_000), _row(0.0260, 190_000), _row(0.0300, 509_999)]  # 累计 799,999 < 80 万
    assert mode_a_target(book, UST) is None
    assert mode_a_target(book, USD) is None
    c = FakeClient(book=book, frr=0.00036, available=1000, credits=CAPITAL_CREDITS)
    run_currency(c, "UST", dict(UST), dry_run=False, verbose=False)
    assert _rates(c) and all(r != pytest.approx(0.0270) for r in _rates(c))  # 没有墙,不挂墙前价


def test_base_wall_below_floor_is_skipped_into_stage2_not_mode_b():
    # USD 0.014% 处 670 万基础墙 < 0.020:跳过,第二阶段从 0.020 开始
    book = [
        _row(0.0140, 1_000_000),
        _row(0.0200, 300_000),
        _row(0.0210, 300_000),
        _row(0.0220, 300_000),
        _row(0.0230, 300_000),  # 0.020 桶 300k >= 50k → 单桶达标,目标 0.020
    ]
    scan = mode_a_scan(book, USD)
    assert scan["base_rate"] == pytest.approx(0.014)
    # 2026-12-30 保底 0.026:第二阶段从 0.026 起;簿上最高只到 0.023 → 无目标墙,走模式 B
    assert scan["start_bucket"] == 26
    assert scan["target_rate"] is None


def test_stage2_starts_above_base_and_not_below_floor():
    book = [_row(0.0260, 399_999), _row(0.0265, 400_000)]  # UST 同桶合计 799,999 < 80 万,不触发直接插队
    scan = mode_a_scan(book, UST)
    assert scan["start_bucket"] == 27  # 基础墙桶本身不计入第二阶段累计
    book2 = [_row(0.0180, 1_000_000)]
    assert mode_a_scan(book2, USD)["start_bucket"] == 26


# ---------------------------------------------------------------- stage 2 thick

USD_THICK = [
    _row(0.0250, 1_000_000),   # 基础墙(>= 80 万,< 150 万不直接插队)
    _row(0.0260, 40_000),      # < 50k,累计 40k < 250k
    _row(0.0270, 40_000),      # < 50k,累计 80k < 250k
    _row(0.0280, 300_000),     # 单桶 >= 50k → 目标 0.028
    _row(0.0300, 200_000),
]
UST_THICK = [
    _row(0.0250, 900_000),     # 基础墙 (>= 40 万)
    _row(0.0260, 40_000),
    _row(0.0270, 30_000),
    _row(0.0280, 200_000),     # 单桶 >= 50k → 目标 0.028
    _row(0.0300, 200_000),
]


def test_stage2_thick_accumulation_usd_and_ust():
    usd = mode_a_scan(USD_THICK, USD)
    assert usd["path"] == "normal" and usd["target_rate"] == pytest.approx(0.028)
    assert usd["cum_at_target"] == pytest.approx(380_000)
    ust = mode_a_scan(UST_THICK, UST)
    assert ust["path"] == "normal" and ust["target_rate"] == pytest.approx(0.028)
    # USD、UST 第二阶段门槛相同(25 万 / 单桶 5 万),同一本书结果一致
    assert mode_a_scan(USD_THICK, UST)["target_rate"] == pytest.approx(0.028)
    assert wall_front_rate(0.028, USD) == pytest.approx(0.0270)


def test_stage2_runs_out_of_book_without_target_falls_back_to_mode_b():
    book = [_row(0.0250, 1_000_000), _row(0.0260, 40_000), _row(0.0270, 40_000)]  # 均 < 50k,累计 80k < 250k
    scan = mode_a_scan(book, USD)
    assert scan["target_rate"] is None
    assert mode_a_target(book, USD) is None
    # 基础墙是最高桶:起点超过最高桶
    top = mode_a_scan([_row(0.0300, 799_999)], UST)
    assert top["base_rate"] == pytest.approx(0.030) and top["target_rate"] is None


# ---------------------------------------------------------------- vacuum

def test_vacuum_three_consecutive_thin_buckets_including_empty_gaps():
    book = [
        _row(0.0250, 1_000_000),  # 基础墙
        _row(0.0260, 100_000),
        _row(0.0270, 20_000),     # 薄
        # 0.028 空桶      薄
        _row(0.0290, 10_000),     # 薄 → 第三根,真空区
        _row(0.0300, 60_000),     # < 100k,不是真空目标
        _row(0.0310, 80_000),
        _row(0.0330, 150_000),    # 第一个 >= 100k → 目标 0.033
    ]
    scan = mode_a_scan(book, USD)
    # 旧真空区规则已取消:0.026 桶 100k >= 50k → 单桶达标,目标 0.026
    assert scan["path"] == "normal"
    assert scan["target_rate"] == pytest.approx(0.026)


def test_vacuum_counter_resets_when_bucket_at_least_50k():
    book = [
        _row(0.0250, 1_000_000),
        _row(0.0260, 20_000),   # 薄 1
        _row(0.0270, 20_000),   # 薄 2
        _row(0.0280, 60_000),   # >= 50k 清零;累计 100k
        _row(0.0290, 20_000),   # 薄 1
        _row(0.0300, 20_000),   # 薄 2
        _row(0.0310, 900_000),
        _row(0.0350, 500_000),
    ]
    scan = mode_a_scan(book, USD)
    assert scan["path"] == "normal"
    assert scan["vacuum_at"] is None
    assert scan["target_rate"] == pytest.approx(0.028)  # 0.028 桶 60k >= 50k → 单桶达标


def test_vacuum_without_later_target_falls_back_to_mode_b():
    book = [
        _row(0.0250, 1_000_000),
        _row(0.0260, 10_000), _row(0.0270, 10_000), _row(0.0280, 10_000),
        _row(0.0300, 40_000), _row(0.0310, 20_000),
    ]
    scan = mode_a_scan(book, USD)
    assert scan["vacuum_at"] is None
    assert scan["target_rate"] is None  # 全部 < 50k 且累计 90k < 250k → 模式 B


def test_vacuum_checked_after_confirm_on_same_bucket():
    # 第三根薄桶之前累计已达标时,按厚盘目标
    book = [_row(0.0250, 1_000_000), _row(0.0260, 1_000_000), _row(0.0270, 0 + 1), ]
    scan = mode_a_scan(book, USD)
    assert scan["path"] == "normal" and scan["target_rate"] == pytest.approx(0.026)


def test_vacuum_shared_threshold_for_ust():
    book = [
        _row(0.0250, 900_000),
        _row(0.0260, 10_000), _row(0.0270, 10_000), _row(0.0280, 10_000),
        _row(0.0300, 45_000),
    ]
    scan = mode_a_scan(book, UST)
    # 全部 < 50k 且累计 75k < 250k → 无目标墙
    assert scan["path"] is None and scan["target_rate"] is None


# ---------------------------------------------------------------- front rate

def test_wall_front_rate_floor():
    assert wall_front_rate(0.0350, USD) == pytest.approx(0.0340)
    assert wall_front_rate(0.0200, USD) == pytest.approx(0.026)
    assert wall_front_rate(0.0265, USD) == pytest.approx(0.026)


# ---------------------------------------------------------------- new offers / split

CAPITAL_CREDITS = [_loan(1, 0.03, amount=100_000)]
NO_WALL_BOOK = [_row(0.0250, 60_000), _row(0.0280, 300_000), _row(0.0330, 300_000)]


def test_no_wall_all_funds_use_mode_b():
    for ccy, cfg in (("USD", USD), ("UST", UST)):
        c = FakeClient(book=NO_WALL_BOOK, frr=0.00036, available=2000, credits=CAPITAL_CREDITS)
        run_currency(c, ccy, dict(cfg), dry_run=False, verbose=False)
        rates = _rates(c)
        assert len(rates) == 3  # 阶梯三档
        assert len(rates) == 3
        assert_scattered(rates, 0.035)  # 深度价 0.028 <= 0.035 → 起挂 0.035,分散在 [0.035, 0.036]


def _split(subs, front=0.0270):
    sniper = sum(a for a, r, _ in subs if r != pytest.approx(front))
    main = sum(a for a, r, _ in subs if r == pytest.approx(front))
    return sniper, main


def test_full_main_position_all_new_funds_go_to_wall_front():
    # 狙击仓已取消:有目标墙时全部可用资金挂墙前 0.0270,不再拆出模式 B 部分
    for available, credits in ((3000, CAPITAL_CREDITS), (10_000, [_loan(1, 0.03, amount=20_000)])):
        c = FakeClient(book=USD_THICK, frr=0.00036, available=available, credits=credits)
        run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
        subs = _submitted(c)
        assert sum(a for a, _, _ in subs) == pytest.approx(available)
        assert_scattered([r for _, r, _ in subs], 0.027)
        assert all(a <= 1500 for a, _, _ in subs)
        assert all(p == 2 for _, _, p in subs)


def test_ust_full_main_position_uses_ust_wall():
    c = FakeClient(book=UST_THICK, frr=0.00036, available=10_000,
                   credits=[_loan(1, 0.03, amount=20_000)])
    run_currency(c, "UST", dict(UST), dry_run=False, verbose=False)
    subs = _submitted(c)
    front = wall_front_rate(mode_a_scan(UST_THICK, UST)["target_rate"], UST)
    assert sum(a for a, _, _ in subs) == pytest.approx(10_000)
    assert_scattered([r for _, r, _ in subs], front)
    assert all(a <= 1500 for a, _, _ in subs)


def test_existing_non_wall_offers_do_not_divert_new_funds():
    now = time.time() * 1000
    c = FakeClient(offers=[_offer(7, 0.0400, 5, now, amount=1200)], book=USD_THICK,
                   frr=0.00036, available=2000, credits=[_loan(1, 0.03, amount=26_800)])
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    subs = _submitted(c)
    assert sum(a for a, _, _ in subs) == pytest.approx(2000)
    assert all(a <= 1500 for a, _, _ in subs)
    assert_scattered([r for _, r, _ in subs], 0.027)


def test_sniper_split_helper_still_available_when_configured():
    cfg = dict(USD, sniper_pct=0.05)
    assert split_sniper_main(1000, 30_000, 1400, cfg) == (0.0, 1000)
    assert split_sniper_main(1000, 30_000, 0, USD) == (0.0, 1000)  # 默认 0:全部主仓


def test_small_capital_all_main_mode_a():
    c = FakeClient(book=USD_THICK, frr=0.0005, available=1000)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert len(_rates(c)) == 3 and assert_scattered(_rates(c), 0.0270) is None


def test_bot_logs_stage_details(capsys):
    c = FakeClient(book=USD_THICK, frr=0.00036, available=0)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    out = capsys.readouterr().out
    assert "第一阶段:基础墙桶 0.025%/日" in out
    assert "第二阶段:厚盘累计" in out and "模式 A 生效" in out


# ---------------------------------------------------------------- existing offers

def test_wall_front_offer_does_not_step_down_while_target_persists():
    now = time.time() * 1000
    c = FakeClient(offers=[_offer(1, 0.0270, 45, now, period=4)], book=USD_THICK, frr=0.00036)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == [] and c.submitted == []
    assert is_wall_front_offer(0.0270, USD_THICK, USD)


def test_wall_front_offer_steps_down_after_target_gone_when_above_depth():
    now = time.time() * 1000
    gone = [_row(0.0200, 400_000), _row(0.0220, 400_000)]  # 无基础墙;深度价 0.022 < 0.0270
    assert mode_a_target(gone, USD) is None
    c = FakeClient(offers=[_offer(1, 0.0270, 45, now, period=4)], book=gone, frr=0.00036)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == [1]
    assert _rates(c) == [pytest.approx(0.0262)]


def test_wall_front_offer_reanchors_when_target_moves():
    now = time.time() * 1000
    moved = [
        _row(0.0250, 1_000_000),
        _row(0.0260, 400_000),
        _row(0.0270, 350_000),
        _row(0.0280, 300_000),
        _row(0.0290, 300_000),
    ]
    # 目标仍是 0.028? 累计到 0.028 = 1.05M,仍 0.028。改成上方变薄使目标上移
    moved = [
        _row(0.0250, 1_000_000),
        _row(0.0260, 40_000),
        _row(0.0270, 40_000),
        _row(0.0280, 40_000),
        _row(0.0290, 40_000),
        _row(0.0300, 700_000),  # 之前各桶 < 50k 且累计 160k < 250k → 目标 0.030,墙前 0.0290
    ]
    assert mode_a_scan(moved, USD)["target_rate"] == pytest.approx(0.030)
    assert is_wall_front_offer(0.0270, moved, USD) is False
    c = FakeClient(offers=[_offer(1, 0.0270, 45, now, period=4)], book=moved, frr=0.00036)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == [1]
    assert len(_rates(c)) == 3
    assert_scattered(_rates(c), 0.0290)  # 15 分钟后对齐到新墙前价,分散在 [0.029, 0.030]


def test_wall_front_offer_under_40_minutes_not_stepped_after_wall_gone():
    now = time.time() * 1000
    gone = [_row(0.0200, 600_000)]
    c = FakeClient(offers=[_offer(1, 0.0270, 20, now, period=4)], book=gone, frr=0.00036)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == []


def test_non_wall_offer_reanchors_to_current_wall_after_15_minutes():
    now = time.time() * 1000
    c = FakeClient(offers=[_offer(1, 0.0360, 41, now)], book=USD_THICK, frr=0.00036)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == [1]
    assert len(_rates(c)) == 3 and assert_scattered(_rates(c), 0.0270) is None


def test_loans_and_credits_never_touched_with_wall():
    c = FakeClient(book=USD_THICK, loans=[_loan(11, 0.01)], credits=[_loan(21, 0.01, amount=50_000)],
                   available=1000)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.closed == []



# ---------------------------------------------------------------- 2h timeout fuse

def test_config_wall_hold_max_minutes_default_and_value():
    assert USD["wall_hold_max_minutes"] == 80 and UST["wall_hold_max_minutes"] == 80
    assert wall_hold_max_minutes({}) == 80
    assert wall_hold_timed_out(79.9, USD) is False
    assert wall_hold_timed_out(80, USD) is True
    assert USD["wall_rescan_minutes"] == 10 and UST["wall_rescan_minutes"] == 10
    assert wall_hold_timed_out(10_000, {"wall_hold_max_minutes": 0}) is False


def test_mode_a_offer_under_120_minutes_held_while_wall_persists():
    now = time.time() * 1000
    for age in (30, 79):
        c = FakeClient(offers=[_offer(1, 0.0270, age, now, period=4)], book=USD_THICK, frr=0.00036)
        run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
        assert c.cancelled == [] and c.submitted == []


def test_mode_a_offer_timeout_same_dead_wall_above_depth_steps_down_mode_b():
    now = time.time() * 1000
    # USD_THICK:深度价 0.025 < 0.0270 → 超时释放后按模式 B 降 0.0008
    c = FakeClient(offers=[_offer(1, 0.0270, 120, now, period=4)], book=USD_THICK, frr=0.00036)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=True)
    assert c.cancelled == [1]
    assert _rates(c) == [pytest.approx(0.0262)]
    assert _rates(c) != [pytest.approx(0.0270)]  # 不在原死墙价重挂
    # 新单利率已不是墙前价,之后按模式 B 正常每 40 分钟降
    assert is_wall_front_offer(0.0262, USD_THICK, USD) is False


def test_mode_a_timeout_then_next_step_waits_40_minutes_no_loop():
    now = time.time() * 1000
    c = FakeClient(offers=[_offer(1, 0.0270, 180, now, period=4)], book=USD_THICK, frr=0.00036)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert _rates(c) == [pytest.approx(0.0262)]
    new_id = c.offers[0][0]
    c.submitted.clear(); c.cancelled.clear()
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == [] and c.submitted == []
    # 40 分钟后再降一档
    OFFER_BORN.clear()  # 模拟重启:年龄改由交易所 created_ms 决定
    c.offers = [_offer(new_id, 0.0262, 41, time.time() * 1000, period=4)]
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert _rates(c) == [pytest.approx(0.0260)]  # 保底 0.026


def test_mode_a_timeout_same_dead_wall_at_or_below_depth_stays_put():
    now = time.time() * 1000
    # 基础墙在 0.014(< 0.020),第二阶段目标桶 0.020 → 墙前价 0.020 = 保底;深度价 <= 0.020 或更高都不该撤单
    book = [_row(0.0140, 1_000_000), _row(0.0200, 1_200_000), _row(0.0210, 100_000)]
    scan = mode_a_scan(book, USD)
    # 保底 0.026 后该簿没有模式 A 目标墙 → 模式 B;0.020 的挂单抬回保底 0.026
    assert scan["target_rate"] is None
    c = FakeClient(offers=[_offer(1, 0.0200, 300, now, period=2)], book=book, frr=0.00036)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == [1] and _rates(c) == [pytest.approx(0.0260)]
    # 再跑一轮仍然不动,没有反复撤挂
    c.cancelled.clear(); c.submitted.clear()
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == [] and c.submitted == []


def test_mode_a_offer_wall_disappeared_falls_back_to_mode_b_regardless_of_timeout():
    now = time.time() * 1000
    gone = [_row(0.0200, 400_000), _row(0.0220, 400_000)]  # 无基础墙;深度价 0.022 < 0.0270
    for n, age in enumerate((10, 300)):
        for t in (OFFER_BORN, OFFER_START_RATE):
            t.clear()
        c = FakeClient(offers=[_offer(1 + n, 0.0270, age, now, period=4)], book=gone, frr=0.00036)
        run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
        if age < 40:
            assert c.cancelled == []
        else:
            assert c.cancelled == [1 + n]
            assert _rates(c) == [pytest.approx(0.0262)]


def test_mode_a_offer_wall_moved_reanchors_to_new_wall():
    now = time.time() * 1000
    moved = [
        _row(0.0250, 1_000_000),
        _row(0.0260, 40_000),
        _row(0.0270, 40_000),
        _row(0.0280, 40_000),
        _row(0.0290, 40_000),
        _row(0.0300, 700_000),
    ]
    assert mode_a_scan(moved, USD)["target_rate"] == pytest.approx(0.030)
    c = FakeClient(offers=[_offer(1, 0.0270, 50, now, period=4)], book=moved, frr=0.00036)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == [1]
    assert len(_rates(c)) == 3 and assert_scattered(_rates(c), 0.0290) is None


def test_timeout_uses_exchange_created_time_after_restart():
    now = time.time() * 1000
    # 内存表为空(模拟重启),年龄来自交易所 created_ms
    OFFER_BORN.clear()
    c = FakeClient(offers=[_offer(9, 0.0270, 121, now, period=4)], book=USD_THICK, frr=0.00036)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == [9]


# ---------------------------------------------------------------- 15 分钟重新对齐 + 120 分钟死墙超时

MOVED_UP = [
    _row(0.0250, 1_000_000),
    _row(0.0260, 40_000),
    _row(0.0270, 40_000),
    _row(0.0280, 40_000),
    _row(0.0290, 40_000),
    _row(0.0300, 700_000),   # 目标墙 0.030 → 墙前 0.0290
]
MOVED_DOWN = [
    _row(0.0250, 1_000_000),
    _row(0.0260, 1_100_000),  # 目标墙 0.026 → 墙前 0.0250
]


def test_rescan_reanchors_up_when_wall_moves_up_after_15_minutes():
    now = time.time() * 1000
    assert mode_a_scan(MOVED_UP, USD)["target_rate"] == pytest.approx(0.030)
    c = FakeClient(offers=[_offer(1, 0.0270, 16, now, period=3)], book=MOVED_UP, frr=0.00036)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == [1]
    subs = _submitted(c)
    assert len(subs) == 3
    assert_scattered([r for _, r, _ in subs], 0.0290)
    assert all(p == (120 if r + 1e-9 >= 0.030 else 2) for _, r, p in subs)  # 按每笔自身利率定天期


def test_rescan_reanchors_down_when_wall_moves_down_after_15_minutes():
    now = time.time() * 1000
    assert mode_a_scan(MOVED_DOWN, USD)["target_rate"] == pytest.approx(0.026)
    c = FakeClient(offers=[_offer(1, 0.0270, 16, now, period=3)], book=MOVED_DOWN, frr=0.00036)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == [1]
    assert _submitted(c) == [(500.0, pytest.approx(0.0260), 2)]  # 墙前 0.025 被保底 0.026 抬起,单档


def test_offer_under_10_minutes_not_churned_when_wall_shifts():
    now = time.time() * 1000
    for book in (MOVED_UP, MOVED_DOWN):
        for t in (OFFER_BORN, OFFER_START_RATE):
            t.clear()
        c = FakeClient(offers=[_offer(1, 0.0270, 9, now, period=3)], book=book, frr=0.00036)
        run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
        assert c.cancelled == [] and c.submitted == []


def test_same_wall_under_60_minutes_holds_queue_position():
    now = time.time() * 1000
    for age in (16, 45, 79):
        for t in (OFFER_BORN, OFFER_START_RATE):
            t.clear()
        c = FakeClient(offers=[_offer(1, 0.0270, age, now, period=3)], book=USD_THICK, frr=0.00036)
        run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
        assert c.cancelled == [] and c.submitted == []


def test_dead_wall_timeout_at_60_then_no_bounce_back_after_15_minutes():
    now = time.time() * 1000
    c = FakeClient(offers=[_offer(1, 0.0270, 120, now, period=3)], book=USD_THICK, frr=0.00036)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == [1]
    assert _rates(c) == [pytest.approx(0.0262)]
    assert bot.DEAD_WALL_FRONT["USD"] == pytest.approx(0.0270)
    # 15 分钟后同一死墙仍在:不回挂 0.0270,也不再降(未满 40 分钟)
    new_id = c.offers[0][0]
    c.offers = [_offer(new_id, 0.0262, 16, time.time() * 1000, period=3)]
    c.submitted.clear(); c.cancelled.clear()
    OFFER_BORN.clear(); OFFER_START_RATE.clear()
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == [] and c.submitted == []
    # 40 分钟后继续按模式 B 降一档,仍然不回死墙
    c.offers = [_offer(new_id, 0.0262, 41, time.time() * 1000, period=3)]
    OFFER_BORN.clear(); OFFER_START_RATE.clear()
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert _rates(c) == [pytest.approx(0.0260)]  # 保底 0.026
    # 再过很久,同一死墙仍在:继续模式 B,不会跳回 0.0270
    nid = c.offers[0][0]
    c.submitted.clear(); c.cancelled.clear()
    c.offers = [_offer(nid, 0.0254, 41, time.time() * 1000, period=3)]
    OFFER_BORN.clear(); OFFER_START_RATE.clear()
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    # 两段式保底:0.0254 在 [0.022, 0.026) 内,不再抬回 0.026;在当前利率只挂了 41 分钟(< 60),保持不动
    assert c.cancelled == [] and c.submitted == []
    assert [round(float(o[14]) * 100, 7) for o in c.offers] == [pytest.approx(0.0254)]


def test_after_dead_wall_moves_offers_reanchor_to_new_wall():
    now = time.time() * 1000
    c = FakeClient(offers=[_offer(1, 0.0270, 121, now, period=3)], book=USD_THICK, frr=0.00036)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert _rates(c) == [pytest.approx(0.0262)]
    new_id = c.offers[0][0]
    # 死墙移到别的桶:目标墙 0.030,墙前 0.0290
    c.book = MOVED_UP
    c.offers = [_offer(new_id, 0.0262, 16, time.time() * 1000, period=3)]
    c.submitted.clear(); c.cancelled.clear()
    OFFER_BORN.clear(); OFFER_START_RATE.clear()
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert "USD" not in bot.DEAD_WALL_FRONT
    assert c.cancelled == [new_id]
    assert len(_rates(c)) == 3 and assert_scattered(_rates(c), 0.0290) is None


def test_dead_wall_memory_cleared_when_mode_a_has_no_target():
    now = time.time() * 1000
    bot.DEAD_WALL_FRONT["USD"] = 0.0270
    gone = [_row(0.0200, 400_000), _row(0.0220, 400_000)]  # 无基础墙;深度价 0.022 < 0.0270
    assert mode_a_target(gone, USD) is None
    c = FakeClient(offers=[_offer(1, 0.0262, 5, now, period=3)], book=gone, frr=0.00036)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert "USD" not in bot.DEAD_WALL_FRONT


def test_new_period_tiers():
    from lending.pricing import period_for_rate
    assert period_for_rate(0.0259) == 2
    assert period_for_rate(0.0260) == 2
    assert period_for_rate(0.028999) == 2
    assert period_for_rate(0.0290) == 2
    assert period_for_rate(0.0299) == 2
    assert period_for_rate(0.0300) == 120
    assert period_for_rate(0.0300001) == 120
    assert period_for_rate(0.0359) == 120
    assert period_for_rate(0.0360) == 120
    assert period_for_rate(0.0450) == 120
    assert period_for_rate(0.0460) == 120
    assert period_for_rate(0.0700) == 120


# ---------------------------------------------------------------- 新门槛 + 巨型墙直接插队

def test_new_stage_thresholds_ust_and_usd():
    # UST:基础墙 40 万,第二阶段 0.026 桶 150k >= 50k → 单桶达标
    ust_book = [_row(0.0250, 500_000), _row(0.0260, 150_000), _row(0.0270, 250_000)]
    scan = mode_a_scan(ust_book, UST)
    assert scan["base_rate"] == pytest.approx(0.025)
    assert scan["path"] == "normal" and scan["target_rate"] == pytest.approx(0.026)
    assert scan["cum_at_target"] == pytest.approx(150_000)
    # USD:基础墙 80 万,第二阶段 0.026 桶 300k >= 50k → 单桶达标
    usd_book = [_row(0.0250, 1_000_000), _row(0.0260, 300_000), _row(0.0270, 500_000)]
    scan = mode_a_scan(usd_book, USD)
    assert scan["base_rate"] == pytest.approx(0.025)
    assert scan["path"] == "normal" and scan["target_rate"] == pytest.approx(0.026)
    assert scan["cum_at_target"] == pytest.approx(300_000)
    assert mode_a_scan([_row(0.0250, 600_000), _row(0.0260, 400_000)], UST)["target_rate"] == pytest.approx(0.026)


def test_stage1_mega_wall_above_floor_front_runs_directly():
    for cfg in (USD, UST):
        book = [
            _row(0.0300, 4_000_000),   # 基础墙 >= 4M 且 >= 0.020 → 直接目标墙
            _row(0.0310, 10_000),
            _row(0.0320, 10_000),
            _row(0.0330, 10_000),
            _row(0.0360, 2_000_000),
        ]
        scan = mode_a_scan(book, cfg)
        assert scan["path"] == "direct"
        assert scan["target_rate"] == pytest.approx(0.030)
        assert wall_front_rate(scan["target_rate"], cfg) == pytest.approx(0.0290)
    # 低于 4M 的基础墙仍进入第二阶段
    scan = mode_a_scan([_row(0.0300, 799_999), _row(0.0310, 900_000)], UST)
    assert scan["path"] == "normal" and scan["target_rate"] == pytest.approx(0.031)


def test_stage1_mega_wall_below_floor_still_skips_into_stage2():
    book = [
        _row(0.0140, 1_000_000),   # 巨型但 < 0.020 → 跳过
        _row(0.0200, 300_000),   # >= 50k → 单桶达标,目标 0.020
        _row(0.0210, 300_000),
        _row(0.0220, 300_000),
    ]
    scan = mode_a_scan(book, USD)
    assert scan["base_rate"] == pytest.approx(0.014)
    assert scan["start_bucket"] == 26
    assert scan["target_rate"] is None


def test_bot_logs_mega_wall_direct_front_run(capsys):
    book = [_row(0.0300, 5_000_000), _row(0.0340, 2_000_000)]
    c = FakeClient(book=book, frr=0.00036, available=1000)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    out = capsys.readouterr().out
    assert "巨型墙直接插队" in out
    assert len(_rates(c)) == 3 and assert_scattered(_rates(c), 0.0290) is None


# ---------------------------------------------------------------- P2 截断时模式 A 自动补扫 P3

def _truncated_p2_no_wall():
    # 250 档卖盘,每档 1,000,分散在不同 0.001% 桶,没有任何基础墙;另加借款方档位不计入卖盘
    rows = [_row(0.0200 + i * 0.0010, 1_000) for i in range(250)]
    rows.append([0.0190 / 100, 2, 1, -50_000])
    return rows


P3_WITH_WALL = [
    _row(0.0250, 1_000_000),
    _row(0.0260, 40_000),
    _row(0.0270, 40_000),
    _row(0.0280, 300_000),   # >= 50k → 目标 0.028
]


def test_p2_truncated_without_wall_falls_back_to_p3_and_finds_wall(capsys):
    p2 = _truncated_p2_no_wall()
    assert sum(1 for r in p2 if r[3] > 0) == 250
    assert mode_a_target(p2, USD) is None
    assert mode_a_scan(P3_WITH_WALL, USD)["target_rate"] == pytest.approx(0.028)
    c = FakeClient(book=p2, frr=0.00036, available=1000)
    c.book_p3 = P3_WITH_WALL
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert "book/fUSD/P2?len=250" in c.book_paths
    assert "book/fUSD/P3?len=250" in c.book_paths
    out = capsys.readouterr().out
    assert "P2 卖盘满 250 档截断且未找到目标墙，自动补扫 P3" in out
    assert "P3 补扫找到目标墙桶 0.028%/日" in out
    assert "P3 向上取整补偿" in out
    assert _rates(c) == [pytest.approx(0.0260)]  # P3 墙 0.028 → 0.028 - 0.001 - 0.001


def test_p2_truncated_and_p3_without_wall_stays_mode_b(capsys):
    c = FakeClient(book=_truncated_p2_no_wall(), frr=0.00036, available=1000)
    c.book_p3 = [_row(0.0300, 20_000), _row(0.0400, 20_000)]
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert "book/fUSD/P3?len=250" in c.book_paths
    assert "P3 补扫仍未找到目标墙" in capsys.readouterr().out
    assert _rates(c) and all(r != pytest.approx(0.0270) for r in _rates(c))  # 没有墙,不挂墙前价


def test_p2_not_truncated_without_wall_does_not_call_p3():
    p2 = [_row(0.0200 + i * 0.0010, 1_000) for i in range(249)]
    assert mode_a_target(p2, USD) is None
    c = FakeClient(book=p2, frr=0.00036, available=1000)
    c.book_p3 = P3_WITH_WALL
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert not any("/P3" in p for p in c.book_paths)
    assert _rates(c) and all(r != pytest.approx(0.0270) for r in _rates(c))  # 没有墙,不挂墙前价


def test_p2_with_wall_does_not_call_p3_even_if_truncated():
    p2 = list(USD_THICK) + [_row(0.0400 + i * 0.0010, 1_000) for i in range(250 - len(USD_THICK))]
    assert sum(1 for r in p2 if r[3] > 0) == 250
    assert mode_a_scan(p2, USD)["target_rate"] is not None
    c = FakeClient(book=p2, frr=0.00036, available=1000)
    c.book_p3 = P3_WITH_WALL
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert not any("/P3" in p for p in c.book_paths)


def test_new_defaults_rescan_step_and_usd_depth():
    from lending.pricing import wall_rescan_minutes
    assert USD["wall_rescan_minutes"] == 10 and UST["wall_rescan_minutes"] == 10
    assert wall_rescan_minutes({}) == 10
    assert USD["rate_step_minutes"] == 30 and UST["rate_step_minutes"] == 30
    assert USD["rate_step_pct"] == 0.0008 and UST["rate_step_pct"] == 0.0008
    assert USD["ask_depth_target"] == 350000 and UST["ask_depth_target"] == 350000
    assert USD["wall_hold_max_minutes"] == 80 and UST["wall_hold_max_minutes"] == 80
    # 10 分钟后即可重新对齐
    now = time.time() * 1000
    c = FakeClient(offers=[_offer(1, 0.0270, 10, now, period=3)], book=MOVED_UP, frr=0.00036)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == [1] and len(_rates(c)) == 3
    assert_scattered(_rates(c), 0.0290)


# ---------------------------------------------------------------- 模式 B:150 万深度、起挂不跟 FRR、P3 深度补扫

def test_mode_b_start_follows_depth_only_above_0030():
    from lending.pricing import mode_b_start_rate
    for cfg in (USD, UST):
        assert cfg["ask_depth_target"] == 350000
        assert mode_b_start_rate(0.0350, cfg) == pytest.approx(0.0350)   # = 0.035 → 0.035
        assert mode_b_start_rate(0.0351, cfg) == pytest.approx(0.0351)   # > 0.035 → 直接挂深度价(不减价)
        assert mode_b_start_rate(0.0400, cfg) == pytest.approx(0.0400)
        assert mode_b_start_rate(0.0331, cfg) == pytest.approx(0.0350)
        assert mode_b_start_rate(0.0330, cfg) == pytest.approx(0.0350)   # <= 0.035 → 0.035
        assert mode_b_start_rate(0.0210, cfg) == pytest.approx(0.0350)
        assert mode_b_start_rate(None, cfg) == pytest.approx(0.0350)     # 取不到 → 0.035
    # 机器人层面:FRR 很高也不拉高起挂
    c = FakeClient(book=[_row(0.0250, 1_000_000)], frr=0.0009, available=500)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert len(_rates(c)) == 3
    assert_scattered(_rates(c), 0.035)  # 模式 B 起挂 0.035,分散在 [0.035, 0.036]


def test_mode_b_step_down_clamps_to_live_depth():
    now = time.time() * 1000
    # 不再夹深度价:0.0360 - 0.0008 = 0.0352,即使深度价 0.0355 更高
    book = [_row(0.0200, 100_000), _row(0.0355, 699_999)]  # USD 35 万深度在 0.0355;累计 799,999 < 80 万,无模式 A 墙
    c = FakeClient(offers=[_offer(1, 0.0360, 31, now)], book=book, frr=0.0003)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert _rates(c) == [pytest.approx(0.0352)]
    # 深度价 0.0300:正常降 0.0008
    c2 = FakeClient(offers=[_offer(2, 0.0360, 31, now)], book=[_row(0.0300, 400_000)], frr=0.0003)
    run_currency(c2, "USD", dict(USD), dry_run=False, verbose=False)
    assert _rates(c2) == [pytest.approx(0.0352)]


def _p2_truncated_small():
    return [_row(0.0200 + i * 0.0001, 900) for i in range(250)]  # 累计 22.5 万 < 35 万


def test_depth_uses_p3_when_p2_truncated_and_below_1_5m(capsys):
    p3 = [_row(0.0310, 350_000), _row(0.0320, 150_000), _row(0.0330, 150_000), _row(0.0340, 149_999)]  # 各档 < 80 万,累计 799,999 < 80 万,无模式 A 墙
    c = FakeClient(book=_p2_truncated_small(), frr=0.0009, available=500)
    c.book_p3 = p3
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.book_paths.count("book/fUSD/P3?len=250") == 1  # 深度与模式 A 共用同一次 P3
    out = capsys.readouterr().out
    assert "改用 P3 计算" in out
    assert "深度参考价(P3 卖盘累计 350,000) 0.031000%/日" in out
    assert len(_rates(c)) == 3
    assert_scattered(_rates(c), 0.035)  # 深度价 0.031 <= 0.035 → 起挂 0.035


def test_depth_stays_on_p2_when_not_truncated():
    p2 = [_row(0.0200 + i * 0.0001, 1_000) for i in range(100)]
    c = FakeClient(book=p2, frr=0.0009, available=500)
    c.book_p3 = [_row(0.0500, 5_000_000)]
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert not any("/P3" in p for p in c.book_paths)


# ---------------------------------------------------------------- P3 向上取整补偿

def test_wall_front_p2_vs_p3_rounding_compensation():
    from lending.pricing import wall_front_rate
    for cfg in (USD, UST):
        assert wall_front_rate(0.0400, cfg) == pytest.approx(0.0390)
        assert wall_front_rate(0.0400, cfg, from_p3=True) == pytest.approx(0.0380)
        # 保底 0.026
        assert wall_front_rate(0.0200, cfg, from_p3=True) == pytest.approx(0.0260)
        assert wall_front_rate(0.0210, cfg, from_p3=True) == pytest.approx(0.0260)
        assert wall_front_rate(0.0200, cfg) == pytest.approx(0.0260)


def test_bot_p2_wall_0040_places_at_00399():
    book = [_row(0.0400, 5_000_000)]  # P2 巨型墙 0.040%
    c = FakeClient(book=book, frr=0.00036, available=1000)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert not any("/P3" in p for p in c.book_paths)
    assert len(_rates(c)) == 3 and assert_scattered(_rates(c), 0.0390) is None


def test_bot_p3_wall_0040_places_at_00389(capsys):
    c = FakeClient(book=_truncated_p2_no_wall(), frr=0.00036, available=1000)
    c.book_p3 = [_row(0.0400, 5_000_000)]  # 真实 0.0395% 墙在 P3 显示为 0.040%
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    out = capsys.readouterr().out
    assert "P3 向上取整补偿 -0.0010%/日" in out
    assert len(_rates(c)) == 3 and assert_scattered(_rates(c), 0.0380) is None


def test_bot_p3_wall_front_clamped_to_floor():
    p2 = [_row(0.0200 + i * 0.0010, 1_400) for i in range(250)]  # 累计 35 万,最后一档刚好达到深度门槛
    c = FakeClient(book=p2, frr=0.00036, available=1000)
    c.book_p3 = [_row(0.0200, 1_000_000)]
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert len(_rates(c)) == 3 and assert_scattered(_rates(c), 0.050) is None  # 模式 B 起挂上限 0.050,分散在 [0.050, 0.051]


@pytest.mark.parametrize("currency", ["USD", "UST"])
def test_mode_b_starts_at_350k_cumulative_ask_depth(currency, capsys):
    cfg = USD if currency == "USD" else UST
    book = [_row(0.0300, 300_000), _row(0.0400, 40_000), _row(0.0420, 10_000), _row(0.0440, 100_000)]
    # 先检查纯深度计算;0.030 档累计 30 万 >= 旧门槛 25 万,但未到 35 万
    from lending.pricing import ask_depth_rate_from_book, ask_depth_target
    assert ask_depth_rate_from_book(book, ask_depth_target(cfg)) == pytest.approx(0.042)
    assert cfg["wall_confirm_amount"] == 250000
    no_wall = [_row(0.0200, 300_000), _row(0.0400, 40_000), _row(0.0420, 100_000)]
    c = FakeClient(book=no_wall, frr=0.00036, available=1000)
    run_currency(c, currency, dict(cfg), dry_run=False, verbose=False)
    out = capsys.readouterr().out
    assert "深度参考价(P2 卖盘累计 350,000) 0.042000%/日" in out
    assert len(_rates(c)) == 3 and assert_scattered(_rates(c), 0.042) is None


@pytest.mark.parametrize("currency", ["USD", "UST"])
def test_mode_b_truncated_p2_with_250k_uses_p3_depth(currency, capsys):
    cfg = USD if currency == "USD" else UST
    c = FakeClient(book=_truncated_p2_no_wall(), frr=0.00036, available=1000)  # P2 累计 25 万 < 35 万
    c.book_p3 = [_row(0.0200, 1_000_000)]
    run_currency(c, currency, dict(cfg), dry_run=False, verbose=False)
    out = capsys.readouterr().out
    assert "深度参考价(P3 卖盘累计 350,000) 0.020000%/日" in out
    assert len(_rates(c)) == 3 and assert_scattered(_rates(c), 0.035) is None


# ---------------------------------------------------------------- 80 分钟死墙超时:从当前利率直接降价,不夹深度价

MEGA_WALL_0039 = [_row(0.0390, 89_000_000)]  # 巨型墙在 1.5M 深度内 → 深度价 0.039


def _live_rates(client):
    return [round(float(o[14]) * 100, 7) for o in client.offers]


def _live_periods(client):
    return [int(o[15]) for o in client.offers]


def _reset_offer_state():
    for t in (OFFER_BORN, OFFER_START_RATE):
        t.clear()


def test_dead_wall_timeout_is_80_minutes():
    assert USD["wall_hold_max_minutes"] == 80 and UST["wall_hold_max_minutes"] == 80
    now = time.time() * 1000
    c = FakeClient(offers=[_offer(1, 0.0380, 79, now)], book=MEGA_WALL_0039, frr=0.00039)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == [] and _live_rates(c) == [pytest.approx(0.0380)]


def test_dead_wall_timeout_steps_down_from_current_rate_not_depth(capsys):
    now = time.time() * 1000
    c = FakeClient(offers=[_offer(1, 0.0380, 81, now)], book=MEGA_WALL_0039, frr=0.00039)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == [1]
    assert _live_rates(c) == [pytest.approx(0.0372)]  # 0.0380 - 0.0008,不是深度价 0.039 或 0.032
    assert _live_periods(c) == [120]
    assert bot.DEAD_WALL_FRONT["USD"] == pytest.approx(0.0380)
    assert "死墙超时释放,从当前利率直接降价" in capsys.readouterr().out


def test_dead_wall_followup_steps_every_30_minutes_without_bounce_or_depth_clamp():
    now = time.time() * 1000
    c = FakeClient(offers=[_offer(1, 0.0380, 81, now)], book=MEGA_WALL_0039, frr=0.00039)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert _live_rates(c) == [pytest.approx(0.0372)]
    nid = c.offers[0][0]
    # 16 分钟后:同一死墙仍在,不回挂 0.0380,未满 30 分钟不再降
    c.submitted.clear(); c.cancelled.clear(); _reset_offer_state()
    c.offers = [_offer(nid, 0.0372, 16, time.time() * 1000)]
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == [] and _live_rates(c) == [pytest.approx(0.0372)]
    # 31 分钟后:再降 0.0008,深度价 0.039 不阻挡
    c.submitted.clear(); c.cancelled.clear(); _reset_offer_state()
    c.offers = [_offer(nid, 0.0372, 31, time.time() * 1000)]
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert _live_rates(c) == [pytest.approx(0.0364)]
    # 继续降到跨过 0.030 档,天期按新利率重算(0.0297 → 2 天)
    nid = c.offers[0][0]
    c.submitted.clear(); c.cancelled.clear(); _reset_offer_state()
    c.offers = [_offer(nid, 0.0305, 31, time.time() * 1000)]
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert _live_rates(c) == [pytest.approx(0.0297)] and _live_periods(c) == [2]  # 0.0297 < 0.030 → 2 天


def test_dead_wall_step_down_respects_absolute_floor():
    from lending.pricing import dead_wall_step_target
    assert dead_wall_step_target(0.0204, 0, USD, immediate=True) == pytest.approx(0.0260)
    assert dead_wall_step_target(0.0200, 90, USD) == pytest.approx(0.0260)
    assert dead_wall_step_target(0.0372, 10, USD) == pytest.approx(0.0372)
    # 低于保底 0.026 的挂单抬回 0.026
    now = time.time() * 1000
    c = FakeClient(offers=[_offer(1, 0.0200, 90, now, period=2)], book=[_row(0.0200, 1_000_000)], frr=0.0003)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert c.cancelled == [1] and _live_rates(c) == [pytest.approx(0.0260)]
    # 死墙降价途中 0.0205,31 分钟后降到 0.0200 而不是更低
    bot.DEAD_WALL_FRONT["USD"] = 0.0380
    c = FakeClient(offers=[_offer(2, 0.0205, 31, now, period=2)], book=MEGA_WALL_0039, frr=0.0003)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert _live_rates(c) == [pytest.approx(0.0260)]


def test_pure_mode_b_without_wall_still_uses_depth_start_and_clamp():
    no_wall = [_row(0.0200, 100_000), _row(0.0355, 100_000)]  # 无基础墙;深度价 0.0355
    assert mode_a_target(no_wall, USD) is None
    c = FakeClient(book=no_wall, frr=0.0009, available=500)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert len(_live_rates(c)) == 3
    assert_scattered(_live_rates(c), 0.0355)  # 深度价 > 0.035 → 直接挂深度价,分散在 [R, R+0.001]
    now = time.time() * 1000
    c2 = FakeClient(offers=[_offer(1, 0.0360, 31, now)], book=no_wall, frr=0.0003)
    run_currency(c2, "USD", dict(USD), dry_run=False, verbose=False)
    assert _live_rates(c2) == [pytest.approx(0.0352)]  # 不夹深度价,照降 0.0008
    low = [_row(0.0200, 100_000), _row(0.0250, 100_000)]
    c3 = FakeClient(book=low, frr=0.0009, available=500)
    run_currency(c3, "USD", dict(USD), dry_run=False, verbose=False)
    assert len(_live_rates(c3)) == 3
    assert_scattered(_live_rates(c3), 0.035)  # 深度价 <= 0.035 → 0.035


# ---------------------------------------------------------------- 2026-12-26 17:55 新规则

def test_1755_config_values():
    for c in (USD, UST):
        assert c["wall_direct_front_min_amount"] == 1000000
        assert c["wall_undercut_pct"] == 0.001
        assert c["wall_target_min_amount"] == 50000
        assert c["wall_stage2_max_rate_pct"] == 0.045
        assert c["wall_vacuum_max_amount"] == 20000
        assert c["mode_b_low_depth_threshold_pct"] == 0.035
        assert c["mode_b_low_depth_start_pct"] == 0.035
        assert c["mode_b_depth_undercut_pct"] == 0.0
        assert c["mode_b_min_daily_rate_pct"] == 0.026
        assert c["min_daily_rate_pct"] == 0.026 and c["absolute_min_daily_rate_pct"] == 0.022
        assert c["max_offer_size"] == 1500
    assert USD["wall_base_amount"] == 800000 and UST["wall_base_amount"] == 400000
    assert USD["wall_confirm_amount"] == 250000 and UST["wall_confirm_amount"] == 250000
    assert USD["ask_depth_target"] == 350000 and UST["ask_depth_target"] == 350000


def test_1755_stage1_base_and_direct_1m():
    assert mode_a_scan([_row(0.0250, 400_000)], UST)["base_rate"] == pytest.approx(0.025)
    assert mode_a_scan([_row(0.0250, 399_999)], UST)["base_bucket"] is None
    assert mode_a_scan([_row(0.0250, 800_000)], USD)["base_rate"] == pytest.approx(0.025)
    assert mode_a_scan([_row(0.0250, 799_999)], USD)["base_bucket"] is None
    for cfg in (USD, UST):
        s = mode_a_scan([_row(0.0300, 1_500_000), _row(0.0350, 900_000)], cfg)
        assert s["path"] == "direct" and s["target_rate"] == pytest.approx(0.030)
        s = mode_a_scan([_row(0.0300, 1_499_999), _row(0.0350, 900_000)], cfg)
        assert s["path"] == "direct" and s["target_rate"] == pytest.approx(0.030)
        s = mode_a_scan([_row(0.0300, 999_999), _row(0.0350, 900_000)], cfg)
        assert s["path"] == "direct" and s["base_trigger"] == "cum"
        assert s["target_rate"] == pytest.approx(0.030)
        assert s["reason"] == "累计卖盘达 800,000 直接插队"
        # 单独验证单桶直接插队边界:关闭累计规则时,999,999 仍进入第二阶段
        s = mode_a_scan([_row(0.0300, 999_999), _row(0.0350, 900_000)], {**cfg, "wall_cum_base_amount": 0})
        assert s["path"] != "direct" and s["target_rate"] == pytest.approx(0.035)
    s = mode_a_scan([_row(0.0300, 799_999), _row(0.0350, 900_000)], UST)
    assert s["path"] != "direct" and s["target_rate"] == pytest.approx(0.035)
    # 基础墙 < 0.020 即使 >= 1.5M 也跳过,从 0.020 进入第二阶段
    s = mode_a_scan([_row(0.0140, 1_000_000), _row(0.0200, 300_000), _row(0.0210, 300_000)], USD)
    assert s["path"] != "direct" and s["start_bucket"] == 26
    assert s["target_rate"] is None  # 保底 0.026 起扫,簿上没有更高的桶


def test_direct_front_1m_boundary_keeps_below_floor_rule():
    from lending.pricing import (
        BELOW_FLOOR_FILL_PATH,
        DEFAULT_WALL_BELOW_FLOOR_FILL_AMOUNT,
        DEFAULT_WALL_DIRECT_FRONT_MIN_AMOUNT,
    )
    assert DEFAULT_WALL_DIRECT_FRONT_MIN_AMOUNT == 1_000_000
    assert DEFAULT_WALL_BELOW_FLOOR_FILL_AMOUNT == 1_500_000
    for base_cfg in (USD, UST):
        bare = dict(base_cfg)
        bare.pop("wall_direct_front_min_amount")
        bare.pop("wall_below_floor_fill_amount", None)
        for cfg in (base_cfg, bare):
            for rate in (0.026, 0.030, 0.045):
                s = mode_a_scan([_row(rate, 1_000_000)], cfg)
                assert s["path"] == "direct" and s["target_rate"] == pytest.approx(rate)
            s = mode_a_scan([_row(0.0300, 1_179_289), _row(0.0320, 284_122)], cfg)
            assert s["path"] == "direct" and s["target_rate"] == pytest.approx(0.030)
            assert wall_front_rate(s["target_rate"], cfg) == pytest.approx(0.029)
            for amount in (1_000_000, 1_179_289, 1_500_000):
                s = mode_a_scan([_row(0.0250, amount), _row(0.0270, 300_000)], cfg)
                assert s["path"] == "normal" and s["start_bucket"] == 26
                assert s["target_rate"] == pytest.approx(0.027)
            s = mode_a_scan([_row(0.0250, 1_500_001), _row(0.0270, 300_000)], cfg)
            assert s["path"] == BELOW_FLOOR_FILL_PATH and s["target_rate"] == pytest.approx(0.025)


def test_1755_stage2_vacuum_buckets_still_accumulate():
    # 真空桶 < 20k 与空桶仍累计:0.026 10k + 空 + 0.028 10k + 0.029 240k = 260k >= 250k
    book2 = [_row(0.0250, 1_000_000), _row(0.0260, 10_000), _row(0.0280, 10_000), _row(0.0290, 240_000)]
    s = mode_a_scan(book2, USD)
    assert s["target_rate"] == pytest.approx(0.029) and s["cum_at_target"] == pytest.approx(260_000)


def test_stage2_or_bucket_at_least_50k_triggers_even_when_cum_below_250k():
    for cfg, base_amt in ((USD, 1_000_000), (UST, 500_000)):
        # 0.026 桶 50k:累计 50k < 250k,但单桶 >= 50k → 目标 0.026
        s = mode_a_scan([_row(0.0250, base_amt), _row(0.0260, 50_000), _row(0.0300, 300_000)], cfg)
        assert s["path"] == "normal" and s["target_rate"] == pytest.approx(0.026)
        assert s["cum_at_target"] == pytest.approx(50_000)
        # 49,999 < 50k 且累计 < 250k → 继续;0.028 桶 60k 落点
        s = mode_a_scan([_row(0.0250, base_amt), _row(0.0260, 49_999), _row(0.0280, 60_000)], cfg)
        assert s["target_rate"] == pytest.approx(0.028)


def test_stage2_or_cum_250k_triggers_even_when_bucket_below_50k():
    for cfg, base_amt in ((USD, 1_000_000), (UST, 500_000)):
        # 每桶 < 50k:累计 0.026 45k, 0.027 90k, 0.028 135k, 0.029 180k, 0.030 225k, 0.031 270k >= 250k
        # 0.031 桶本身 45k < 50k,但累计达标 → 目标 0.031
        book = [_row(0.0250, base_amt)] + [_row(0.0260 + i * 0.0010, 45_000) for i in range(6)]
        s = mode_a_scan(book, cfg)
        assert s["path"] == "normal" and s["target_rate"] == pytest.approx(0.031)
        assert s["cum_at_target"] == pytest.approx(270_000)
        # 恰好 250k 也算达标
        book = [_row(0.0250, base_amt)] + [_row(0.0260 + i * 0.0010, 41_000) for i in range(5)] + [_row(0.0310, 45_000)]
        s = mode_a_scan(book, cfg)
        assert s["target_rate"] == pytest.approx(0.031) and s["cum_at_target"] == pytest.approx(250_000)


def test_stage2_or_neither_condition_through_0045_falls_back_to_mode_b():
    for cfg, base_amt in ((USD, 1_000_000), (UST, 500_000)):
        # 0.026~0.045 每桶 10k:全部 < 50k,累计到 0.045 = 200k < 250k → 放弃模式 A
        book = [_row(0.0250, base_amt)] + [_row(0.0260 + i * 0.0010, 10_000) for i in range(20)]
        book.append(_row(0.0500, 5_000_000))  # 0.045 以上的大墙不算
        s = mode_a_scan(book, cfg)
        assert s["target_rate"] is None and s["path"] is None
        assert mode_a_target(book, cfg) is None
    # 机器人层面:USD 走模式 B 起挂 0.035
    book = [_row(0.0250, 1_000_000)] + [_row(0.0260 + i * 0.0010, 10_000) for i in range(20)]
    c = FakeClient(book=book, frr=0.00036, available=2000, credits=CAPITAL_CREDITS)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    assert len(_rates(c)) == 3 and assert_scattered(_rates(c), 0.035) is None


def test_1755_stage2_cap_0045_falls_back_to_mode_b():
    # 0.030 桶 100k >= 50k → 单桶达标,目标 0.030
    book = [_row(0.0250, 1_000_000), _row(0.0300, 100_000), _row(0.0460, 900_000)]
    assert mode_a_scan(book, USD)["target_rate"] == pytest.approx(0.030)
    # 0.045 桶本身达标 → 可以(含上限)
    book2 = [_row(0.0250, 1_000_000), _row(0.0300, 40_000), _row(0.0450, 900_000)]
    assert mode_a_scan(book2, USD)["target_rate"] == pytest.approx(0.045)
    # 0.045 之前全部 < 50k 且累计 < 250k,>= 50k 的桶在 0.050 → 模式 B
    book3 = [_row(0.0250, 1_000_000), _row(0.0300, 40_000), _row(0.0450, 20_000), _row(0.0500, 500_000)]
    assert mode_a_scan(book3, USD)["target_rate"] is None


def test_1755_mode_a_undercut_0001_and_p3_compensation():
    from lending.pricing import wall_front_rate
    for cfg in (USD, UST):
        assert wall_front_rate(0.0400, cfg) == pytest.approx(0.0390)
        assert wall_front_rate(0.0400, cfg, from_p3=True) == pytest.approx(0.0380)
        assert wall_front_rate(0.0205, cfg) == pytest.approx(0.0260)
        assert wall_front_rate(0.0215, cfg, from_p3=True) == pytest.approx(0.0260)


def test_1755_mode_b_start_and_floor():
    from lending.pricing import mode_b_start_rate, depth_step_target, mode_b_depth_floor
    for cfg in (USD, UST):
        assert mode_b_start_rate(0.0400, cfg) == pytest.approx(0.0400)
        assert mode_b_start_rate(0.0350, cfg) == pytest.approx(0.0350)
        assert mode_b_start_rate(0.0330, cfg) == pytest.approx(0.0350)
        assert mode_b_start_rate(0.0255, cfg) == pytest.approx(0.0350)
        assert mode_b_start_rate(None, cfg) == pytest.approx(0.0350)
        assert mode_b_depth_floor(0.0400, cfg) == pytest.approx(0.0400)
        assert mode_b_depth_floor(0.0300, cfg) == pytest.approx(0.0300)
        assert mode_b_depth_floor(None, cfg) == pytest.approx(0.0260)
        # 模式 B 降价下限 0.026
        assert depth_step_target(0.0255, 31, None, cfg) == pytest.approx(0.0260)
        assert depth_step_target(0.0250, 31, 0.0200, cfg) == pytest.approx(0.0260)
        assert depth_step_target(0.0220, 1, None, cfg) == pytest.approx(0.0260)
        # 不再夹深度价
        assert depth_step_target(0.0405, 31, 0.0400, cfg) == pytest.approx(0.0397)
        assert depth_step_target(0.0305, 31, 0.0300, cfg) == pytest.approx(0.0297)


def test_1755_dead_wall_step_down_floor_still_0020():
    from lending.pricing import dead_wall_step_target
    assert dead_wall_step_target(0.0240, 31, USD) == pytest.approx(0.0260)
    assert dead_wall_step_target(0.0205, 31, USD) == pytest.approx(0.0260)
    assert dead_wall_step_target(0.0200, 31, USD) == pytest.approx(0.0260)


# ---------------------------------------------------------------- 第一阶段 0.045% 上限

def test_stage1_base_wall_above_0045_falls_back_to_mode_b():
    for cfg, base_amt in ((UST, 500_000), (USD, 800_000)):
        # 普通基础墙(< 1M)在 0.046 → 放弃模式 A
        s = mode_a_scan([_row(0.0460, base_amt), _row(0.0500, 900_000)], cfg)
        assert s["target_rate"] is None and s["path"] is None
        assert "高于 0.045%" in s["reason"]
        # 巨型墙 >= 1M 在 0.062 → 不直接插队,放弃模式 A
        s = mode_a_scan([_row(0.0300, 10_000), _row(0.0620, 23_500_000)], cfg)
        assert s["target_rate"] is None and s["path"] is None
        assert s["base_rate"] == pytest.approx(0.062)
        # 0.045 本身仍可用:巨型墙直接插队
        s = mode_a_scan([_row(0.0450, 1_000_000)], cfg)
        assert s["path"] == "direct" and s["target_rate"] == pytest.approx(0.045)
        # 0.045 普通基础墙仍进入第二阶段;起点 0.046 超过上限 → 无目标
        # USD 单桶基础墙与累计门槛均为 80 万,关闭累计规则以单独验证第二阶段
        stage2_cfg = {**cfg, "wall_cum_base_amount": 0} if cfg is USD else cfg
        s = mode_a_scan([_row(0.0450, base_amt)], stage2_cfg)
        assert s["base_rate"] == pytest.approx(0.045) and s["target_rate"] is None
        assert "高于 0.045%" not in s["reason"]
        if cfg is USD:
            s = mode_a_scan([_row(0.0450, base_amt)], cfg)
            assert s["path"] == "direct" and s["base_trigger"] == "cum"
            assert s["target_rate"] == pytest.approx(0.045)


def test_stage1_direct_front_run_at_or_below_0045_still_works():
    for cfg in (UST, USD):
        s = mode_a_scan([_row(0.0390, 90_000_000)], cfg)
        assert s["path"] == "direct" and s["target_rate"] == pytest.approx(0.039)
        s = mode_a_scan([_row(0.0440, 2_000_000)], cfg)
        assert s["path"] == "direct" and s["target_rate"] == pytest.approx(0.044)


# ---------------------------------------------------------------- 模式 B 起挂封顶 0.050 + 降价不夹深度价

def test_mode_b_start_capped_at_0050():
    from lending.pricing import mode_b_start_rate
    for cfg in (USD, UST):
        assert cfg["mode_b_max_start_rate_pct"] == 0.05
        assert mode_b_start_rate(0.0548, cfg) == pytest.approx(0.0500)
        assert mode_b_start_rate(0.0500, cfg) == pytest.approx(0.0500)
        assert mode_b_start_rate(0.0420, cfg) == pytest.approx(0.0420)
        assert mode_b_start_rate(0.0300, cfg) == pytest.approx(0.0350)
        assert mode_b_start_rate(None, cfg) == pytest.approx(0.0350)


def test_mode_b_step_down_ignores_live_depth_and_floors_0025():
    from lending.pricing import depth_step_target, period_for_rate
    now = time.time() * 1000
    # UST:35 万深度价停在 0.0548,0.050 挂满 30 分钟仍降到 0.0492
    book = [_row(0.0300, 100_000), _row(0.0548, 300_000), _row(0.0620, 20_000_000)]
    assert mode_a_target(book, UST) is None
    c = FakeClient(offers=[_offer(1, 0.0500, 31, now)], book=book, frr=0.0005)
    run_currency(c, "UST", dict(UST), dry_run=False, verbose=False)
    assert c.cancelled == [1]
    assert _rates(c) == [pytest.approx(0.0492)]
    assert _submitted(c)[0][2] == period_for_rate(0.0492) == 120
    # 未满 30 分钟不降
    c0 = FakeClient(offers=[_offer(2, 0.0500, 29, now)], book=book, frr=0.0005)
    run_currency(c0, "UST", dict(UST), dry_run=False, verbose=False)
    assert c0.cancelled == []
    for cfg in (USD, UST):
        assert depth_step_target(0.0500, 30, 0.0548, cfg) == pytest.approx(0.0492)
        assert depth_step_target(0.0255, 30, 0.0548, cfg) == pytest.approx(0.0260)
        assert depth_step_target(0.0250, 300, 0.0548, cfg) == pytest.approx(0.0260)


def test_mode_a_wall_takes_over_mode_b_offer_after_10_minutes():
    now = time.time() * 1000
    # 模式 B 挂在 0.0492,此时出现 USD 模式 A 巨墙 0.039 → 墙前 0.038;满 10 分钟接管
    c = FakeClient(offers=[_offer(1, 0.0492, 11, now)], book=USD_THICK, frr=0.0003)
    run_currency(c, "USD", dict(USD), dry_run=False, verbose=False)
    front = wall_front_rate(mode_a_scan(USD_THICK, USD)["target_rate"], USD)
    assert c.cancelled == [1]
    assert len(_rates(c)) == 3 and assert_scattered(_rates(c), front) is None
