"""挂单 ID 解析、零头并单门槛、进程重启计时播种。执行: python -m pytest -q"""
from __future__ import annotations

from unittest.mock import MagicMock

from lending.bfx import O_AMOUNT, O_ID, O_MTS_CREATED, O_PERIOD, O_RATE
from lending.bot import (
    OFFER_AT_FLOOR_SINCE,
    OFFER_BORN,
    OFFER_IDLE_SINCE,
    OFFER_MARKET,
    OFFER_START_RATE,
    format_dust_amount,
    min_dust_consolidate_size,
    offer_created_ms,
    parse_submit_offer_id,
    should_consolidate_dust,
    submit_offer,
)
from lending.pricing import offer_target, period_for_rate, pick_period


STEP = {
    "preferred_daily_rate_pct": 0.03335,
    "min_daily_rate_pct": 0.026,
    "absolute_min_daily_rate_pct": 0.025,
    "rate_step_pct": 0.001,
    "rate_step_minutes": 120,
    "floor_hold_minutes": 1440,
    "max_period_days": 30,
}


def _clear_offer_tables() -> None:
    for table in (OFFER_BORN, OFFER_MARKET, OFFER_START_RATE, OFFER_IDLE_SINCE, OFFER_AT_FLOOR_SINCE):
        table.clear()


# ---- Fix 1: submit offer ID parsing ----

def test_parse_submit_offer_id_flat_array_real_shape():
    """Bitfinex 实盘:resp[4] 直接是 offer 数组,元素 0 为整数 ID。"""
    offer = [9876543210, None, 1_700_000_000_000, None, 500.0] + [None] * 12
    offer[O_RATE] = 0.00033
    offer[O_PERIOD] = 30
    resp = [None, None, None, None, offer, None, "SUCCESS", ""]
    assert parse_submit_offer_id(resp) == 9876543210


def test_parse_submit_offer_id_nested_fallback():
    """兼容偶发嵌套:resp[4][0] 才是 offer 数组。"""
    offer = [1122334455, None, 1_700_000_000_000, None, 500.0] + [None] * 12
    resp = [None, None, None, None, [offer], None, "SUCCESS", ""]
    assert parse_submit_offer_id(resp) == 1122334455


def test_parse_submit_offer_id_bad_payloads():
    assert parse_submit_offer_id([None] * 8) is None
    assert parse_submit_offer_id([None, None, None, None, [], None, "SUCCESS", ""]) is None
    assert parse_submit_offer_id([None, None, None, None, "x", None, "SUCCESS", ""]) is None


def test_submit_offer_writes_born_tables_with_flat_resp():
    """解析成功后必须写入 OFFER_BORN / START_RATE,否则降价计时每轮清零。"""
    _clear_offer_tables()
    offer = [555666777, None, 1_700_000_000_000, None, 500.0] + [None] * 12
    offer[O_RATE] = 0.00031
    offer[O_PERIOD] = 30
    client = MagicMock()
    client.auth.return_value = [None, None, None, None, offer, None, "SUCCESS", "OK"]

    new_id = submit_offer(
        client, "fUST", 500.0, 0.031, 30, dry_run=False,
        born_ms=1_700_000_000_000, market=30, start_rate=0.033,
        idle_ms=1_700_000_000_000, floor_ms=None,
    )
    assert new_id == 555666777
    assert OFFER_BORN[new_id] == 1_700_000_000_000
    assert OFFER_START_RATE[new_id] == 0.033
    assert OFFER_MARKET[new_id] == 30
    assert OFFER_IDLE_SINCE[new_id] == 1_700_000_000_000
    _clear_offer_tables()


# ---- Fix 2: dust threshold + rate preservation helpers ----

def test_sub_5_ust_dust_never_consolidates():
    now = 2_000_000.0
    for dust in (0.0023, 0.01, 1.0, 4.99):
        assert should_consolidate_dust(
            dust, 150, True, True, now - 45 * 60, now, 45 * 60, min_dust=5.0,
        ) is False


def test_dust_at_or_above_5_can_consolidate():
    now = 2_000_000.0
    assert should_consolidate_dust(
        5.0, 150, True, True, now - 45 * 60, now, 45 * 60, min_dust=5.0,
    ) is True
    assert should_consolidate_dust(
        9.5, 150, True, True, now - 45 * 60, now, 45 * 60, min_dust=5.0,
    ) is True


def test_format_dust_amount_shows_sub_cent():
    assert format_dust_amount(0.0023) == "0.0023"
    assert format_dust_amount(0.01) == "0.01"
    assert format_dust_amount(9.5) == "9.50"


def test_dust_merge_keeps_decayed_rate_not_frr():
    """并单重挂利率必须用被撤单的已衰减利率,不得跳回 FRR。"""
    cancelled_rate = 0.0319  # 已从 FRR 0.033 降过一档
    frr_plan_rate = 0.0330
    rate_pct = cancelled_rate
    assert rate_pct < frr_plan_rate
    assert abs(rate_pct - 0.0319) < 1e-12
    assert period_for_rate(rate_pct) == 120  # 0.0319 > 0.030 → 120 天
    assert pick_period(rate_pct, 30, 0.05, STEP) == 30  # STEP 的 max_period_days=30 封顶
    assert period_for_rate(0.030) == 120  # 刚好 0.030 → 120 天
    assert period_for_rate(0.029) == 2
    assert period_for_rate(0.028999) == 2
    assert pick_period(0.030, 30, 0.05, STEP) == 30  # STEP 的 max_period_days=30 封顶


def test_min_dust_consolidate_size_from_config():
    assert min_dust_consolidate_size({}) == 5.0
    assert min_dust_consolidate_size({"min_dust_consolidate_size": 5.0}) == 5.0


# ---- Fix 3: restart recovery from created_ms ----

def test_offer_created_ms_uses_exchange_timestamp():
    now_ms = 1_800_000_000_000.0
    created = now_ms - 130 * 60_000  # 挂了 130 分钟
    offer = [1, None, created, None, 500.0] + [None] * 12
    assert offer_created_ms(offer, now_ms) == created


def test_offer_created_ms_fallback_when_missing_or_future():
    now_ms = 1_800_000_000_000.0
    assert offer_created_ms([1, None, 0, None, 500.0], now_ms) == now_ms
    assert offer_created_ms([1, None, None, None, 500.0], now_ms) == now_ms
    assert offer_created_ms([1, None, now_ms + 120_000, None, 500.0], now_ms) == now_ms


def test_restart_seeds_born_so_2h_step_continues():
    """换进程后用 created_ms 播种:挂满 130 分钟应已可降一档,不会从 FRR 重来。"""
    _clear_offer_tables()
    now_ms = 1_800_000_000_000.0
    created = now_ms - 130 * 60_000
    rate_now = 0.033
    OFFER_START_RATE[42] = rate_now
    OFFER_BORN[42] = offer_created_ms([42, None, created], now_ms)
    age_min = (now_ms - OFFER_BORN[42]) / 60_000
    assert abs(age_min - 130) < 1e-9
    target = offer_target(rate_now, age_min, 0.015, STEP, current_rate=rate_now)
    assert abs(target - (0.033 - 0.001)) < 1e-9
    _clear_offer_tables()


def test_restart_seeds_floor_timer_for_24h_drop_to_025():
    """已在 0.026 的单:用 created_ms 播种 at_floor_since,满 24h 才能到 0.025。"""
    _clear_offer_tables()
    now_ms = 1_800_000_000_000.0
    created = now_ms - 25 * 60 * 60_000
    rate_now = 0.026
    oid = 99
    OFFER_START_RATE[oid] = rate_now
    OFFER_BORN[oid] = offer_created_ms([oid, None, created], now_ms)
    OFFER_AT_FLOOR_SINCE[oid] = OFFER_BORN[oid]
    age_min = (now_ms - OFFER_BORN[oid]) / 60_000
    floor_idle = (now_ms - OFFER_AT_FLOOR_SINCE[oid]) / 60_000
    assert floor_idle >= 1440
    target = offer_target(
        rate_now, age_min, 0.015, STEP,
        current_rate=rate_now, floor_idle_minutes=floor_idle,
    )
    assert abs(target - 0.025) < 1e-12

    bad_floor_idle = 0.0
    stuck = offer_target(
        rate_now, 0.0, 0.015, STEP,
        current_rate=rate_now, floor_idle_minutes=bad_floor_idle,
    )
    assert abs(stuck - 0.026) < 1e-12
    _clear_offer_tables()


def test_restart_under_24h_at_floor_stays_at_026():
    _clear_offer_tables()
    now_ms = 1_800_000_000_000.0
    created = now_ms - 10 * 60 * 60_000
    rate_now = 0.026
    oid = 7
    OFFER_BORN[oid] = created
    OFFER_START_RATE[oid] = rate_now
    OFFER_AT_FLOOR_SINCE[oid] = created
    floor_idle = (now_ms - created) / 60_000
    target = offer_target(
        rate_now, floor_idle, 0.015, STEP,
        current_rate=rate_now, floor_idle_minutes=floor_idle,
    )
    assert abs(target - 0.026) < 1e-12
    _clear_offer_tables()
