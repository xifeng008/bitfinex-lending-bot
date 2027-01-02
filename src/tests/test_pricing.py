"""lending.pricing 纯函数单元测试:定价、拆单、天期上限。执行:python -m pytest -q"""
from lending.pricing import (
    _BANDS_CACHE,
    choose_pricing_bands,
    clamp_period,
    decayed_percentile,
    group_rates,
    percentile,
    pick_period,
    plan_new_offers,
    remember_bands,
    short_market,
    restore_long_market,
    should_switch_to_short,
    split_amount,
    target_rate,
)

CFG = {
    "min_offer_size": 150, "max_offer_size": 5000, "num_ladder_steps": 4,
    "min_daily_rate_pct": 0.01, "start_percentile": 80, "floor_percentile": 40,
    "decay_minutes": 90, "max_period_days": 30, "reprice_tolerance_pct": 0.5,
    "rung_spread_percentile": 5, "fast_fill_share": 0,
    "switch_to_short_after_minutes": 45,
}


def test_period_never_exceeds_max_period_days():
    # MAX_PERIOD_DAYS=120: 允许 60/120 天,config 更大也压回 120
    assert clamp_period(120) == 120
    assert clamp_period(121) == 120
    assert clamp_period(60) == 60
    assert clamp_period(30) == 30
    assert clamp_period(7) == 7
    assert clamp_period(1) == 2
    assert clamp_period("abc") == 2
    cfg = dict(CFG, max_period_days=120)
    assert pick_period(0.05, market=120, spike_rate_pct=0.03, cfg=cfg) == 120
    assert pick_period(0.04, market=120, spike_rate_pct=0.03, cfg=cfg) == 120
    assert pick_period(0.08, market=30, spike_rate_pct=0.03, cfg=cfg) == 120
    # config 上限 30 仍会把 60/120 档压回 30
    assert pick_period(0.08, market=30, spike_rate_pct=0.03, cfg=CFG) == 30


def test_pick_period_follows_rate_bands():
    # 用户规则(2027-01-02)2 档:<0.030 → 2;>=0.030(含)→ 120。CFG 的 max_period_days=30 会把 120 压回 30
    assert pick_period(0.05, market=2, spike_rate_pct=0.03, cfg=CFG) == 30
    assert pick_period(0.03, market=2, spike_rate_pct=0.0, cfg=CFG) == 30   # 0.03 >= 0.030 → 120,被上限 30 压回
    c120 = dict(CFG, max_period_days=120)
    assert pick_period(0.03, market=2, spike_rate_pct=0.0, cfg=c120) == 120
    assert pick_period(0.030, market=2, spike_rate_pct=0.0, cfg=c120) == 120  # 刚好 0.030 → 120
    assert pick_period(0.029, market=2, spike_rate_pct=0.0, cfg=c120) == 2
    assert pick_period(0.028999, market=2, spike_rate_pct=0.0, cfg=c120) == 2
    assert pick_period(0.0300001, market=2, spike_rate_pct=0.0, cfg=c120) == 120
    assert pick_period(0.036, market=2, spike_rate_pct=0.0, cfg=c120) == 120
    assert pick_period(0.0299, market=30, spike_rate_pct=0.03, cfg=CFG) == 2  # < 0.030 → 2
    assert pick_period(0.026, market=30, spike_rate_pct=0.03, cfg=CFG) == 2  # 边界 0.026
    assert pick_period(0.0259, market=30, spike_rate_pct=0.03, cfg=CFG) == 2
    assert pick_period(0.025, market=30, spike_rate_pct=0.03, cfg=CFG) == 2
    assert pick_period(0.024, market=30, spike_rate_pct=0.03, cfg=CFG) == 2
    assert pick_period(0.0239, market=30, spike_rate_pct=0.03, cfg=CFG) == 2
    assert pick_period(0.02, market=30, spike_rate_pct=0.03, cfg=CFG) == 2
    # 市场与尖峰门槛不再决定天期
    for m in (2, 7, 30):
        assert pick_period(0.028, market=m, spike_rate_pct=0.0, cfg=CFG) == 2
        assert pick_period(0.028, market=m, spike_rate_pct=0.01, cfg=CFG) == 2
    # 浮点误差不跨档
    assert pick_period(0.030 - 1e-12, market=30, spike_rate_pct=0, cfg=CFG) == 30  # 1e-12 在浮点容忍内,视为刚好 0.030
    assert pick_period(0.030 + 1e-12, market=30, spike_rate_pct=0, cfg=CFG) == 30
    assert pick_period(0.026 - 1e-12, market=30, spike_rate_pct=0, cfg=CFG) == 2
    # clamp_period 不会把 7/2 压回 30,上限仍生效
    assert clamp_period(7) == 7 and clamp_period(2) == 2
    assert pick_period(0.05, market=2, spike_rate_pct=0.03, cfg=dict(CFG, max_period_days=5)) == 5


def test_percentile_and_grouping():
    trades = [[1, 0, 100, 0.0002, 2], [2, 0, 100, 0.0001, 2], [3, 0, 100, 0.0003, 7],
              [4, 0, 100, 0.0004, 120], [5, 0, 100, None, 2]]
    bands = group_rates(trades, (2, 7))
    assert bands[2] == [0.01, 0.02] and bands[7] == [0.03]
    assert 120 not in bands
    assert percentile([], 50) == 0.0
    r = [0.01, 0.02, 0.03, 0.04, 0.05]
    assert percentile(r, 0) == 0.01 and percentile(r, 100) == 0.05 and percentile(r, 40) == 0.03


def test_decay_from_start_to_floor():
    assert decayed_percentile(90, 40, 240, 0) == 90
    assert decayed_percentile(90, 40, 240, 120) == 65
    assert decayed_percentile(90, 40, 240, 1000) == 40
    assert decayed_percentile(90, 40, 0, 1000) == 90  # 不递减


def test_target_rate_respects_floor_and_rungs():
    rates = sorted(0.01 + i * 0.001 for i in range(100))  # 0.010 .. 0.109
    assert abs(target_rate(rates, CFG, 0) - 0.09) < 1e-9        # 第 80 分位
    assert abs(target_rate(rates, CFG, 90) - 0.05) < 1e-9       # 衰减到第 40 分位
    # 分位先封顶在成交带,再套 min_daily:带够高时抬到下限
    floor_cfg = dict(CFG, start_percentile=0, floor_percentile=0, rung_spread_percentile=0,
                     min_daily_rate_pct=0.025)
    assert abs(target_rate([0.01, 0.02, 0.03, 0.04, 0.05], floor_cfg, 0) - 0.025) < 1e-9
    # 带最高价低于 min_daily 时仍按用户下限挂出
    assert target_rate([0.001], dict(CFG, min_daily_rate_pct=0.01), 0) == 0.01
    # 向下阶梯:后续 rung 分位更低、利率更低,更好成交(~80/75/70/65)
    assert target_rate(rates, CFG, 0, rung=1) < target_rate(rates, CFG, 0, rung=0)
    assert abs(target_rate(rates, CFG, 0, rung=1) - 0.085) < 1e-9  # 75 分位
    assert abs(target_rate(rates, CFG, 0, rung=2) - 0.08) < 1e-9   # 70 分位
    assert abs(target_rate(rates, CFG, 0, rung=3) - 0.075) < 1e-9  # 65 分位
    # 夹在 floor_percentile,不会低于地板分位
    assert abs(target_rate(rates, dict(CFG, rung_spread_percentile=20), 0, rung=10) - 0.05) < 1e-9
    # 负的 spread 当作 0(不拉开)
    cfg0 = dict(CFG, rung_spread_percentile=-5)
    assert target_rate(rates, cfg0, 0, rung=3) == target_rate(rates, cfg0, 0, rung=0)


def test_target_rate_user_floor_applied_after_tape_cap():
    # 分位 → 封顶在成交带最高价 → 再与 min_daily 取较高者
    # 弱带(最高 0.020)低于用户下限 0.03:按 0.03 挂出
    weak = [0.0170, 0.0190, 0.0197, 0.0200]
    floor = 0.03
    assert target_rate(weak, dict(CFG, start_percentile=90, min_daily_rate_pct=floor), 0) == floor
    assert target_rate(weak, dict(CFG, start_percentile=99, min_daily_rate_pct=floor), 0) == floor
    # 强带(最高 0.0376)高于下限:跟市,不卡在 0.03
    strong = [0.0350, 0.0360, 0.0370, 0.0376]
    cfg = dict(CFG, start_percentile=90, min_daily_rate_pct=floor)
    posted = target_rate(strong, cfg, 0)
    assert posted > floor
    assert posted <= 0.0376
    # 衰减后分位落到下限以下、但带顶仍更高:托在 0.03,同时不强行压回带内更低价
    mid = [0.0200, 0.0210, 0.0370, 0.0376]
    assert abs(target_rate(mid, dict(CFG, min_daily_rate_pct=floor), 90) - floor) < 1e-9
    # 无成交带时仍回落到下限(呼叫端通常会先跳过空带)
    assert target_rate([], dict(CFG, min_daily_rate_pct=floor), 0) == floor


def test_split_amount_never_exceeds_available_and_no_dust():
    assert split_amount(100, CFG) == []
    assert split_amount(160, CFG) == [160.0]
    assert split_amount(437.6, CFG) == [218.8, 218.8]
    parts = split_amount(623.0, CFG)
    assert len(parts) == 4 and all(p >= 150 for p in parts) and sum(parts) <= 623.0
    parts = split_amount(437.5999999, CFG)                      # 浮点尾差
    assert sum(parts) <= 437.5999999
    parts = split_amount(25000, CFG)
    assert len(parts) == 5 and max(parts) <= 5000
    parts = split_amount(120000, CFG)
    assert len(parts) == 24


def test_split_amount_about_500_with_steps_one():
    cfg = dict(CFG, max_offer_size=500, num_ladder_steps=1)
    assert split_amount(500, cfg) == [500.0]
    assert split_amount(1000, cfg) == [500.0, 500.0]
    parts = split_amount(700, cfg)
    assert len(parts) == 2 and all(p == 350.0 for p in parts)  # 约 500 一笔,不是 4×175
    parts = split_amount(623, cfg)
    assert len(parts) == 2 and sum(parts) <= 623 and all(p >= 150 for p in parts)
    assert split_amount(149, cfg) == []


def test_plan_picks_better_market_and_falls_back():
    bands = {2: [0.01, 0.012, 0.014, 0.016, 0.018], 7: [0.02, 0.022, 0.024, 0.026, 0.028]}
    # 默认 share=0:每笔都挑目标价最高的市场(7 天);period 由 pick_period 决定
    plan = plan_new_offers(623, bands, spike_rate_pct=0.05, cfg=CFG)
    assert len(plan) == 4 and all(market == 7 and period == 2 for _, _, period, market in plan)
    assert all(rate >= 0.026 - 1e-9 for _, rate, _, _ in plan)
    assert all(rate <= 0.028 + 1e-9 for _, rate, _, _ in plan)
    plan = plan_new_offers(623, {2: bands[2], 7: []}, spike_rate_pct=0.05, cfg=CFG)
    assert all(market == 2 and period == 2 for _, _, period, market in plan)
    plan = plan_new_offers(623, {2: bands[2], 7: []}, spike_rate_pct=0.015, cfg=CFG)
    assert all(period == 2 for _, _, period, _ in plan)  # 利率 < 0.024 → 2 天,尖峰不再锁天期
    assert plan_new_offers(623, {2: [], 7: []}, 0, CFG) == []
    assert plan_new_offers(100, bands, 0, CFG) == []


def test_plan_splits_fast_fill_share_across_markets():
    bands = {2: [0.01, 0.012, 0.014, 0.016, 0.018], 7: [0.02, 0.022, 0.024, 0.026, 0.028]}
    # share=0.5 仍可用:前一半金额走 2 天,其余走更高利率的 7 天
    plan = plan_new_offers(623, bands, spike_rate_pct=0.05, cfg=dict(CFG, fast_fill_share=0.5))
    assert len(plan) == 4
    markets = [m for _, _, _, m in plan]
    assert markets[:2] == [2, 2] and markets[2:] == [7, 7]
    assert all(period == 2 for _, _, period, market in plan if market == 2)
    assert all(period == 2 for _, _, period, market in plan if market == 7)
    assert plan[0][1] < plan[2][1]

    # share=1:全部走短天期
    plan = plan_new_offers(623, bands, 0.05, dict(CFG, fast_fill_share=1))
    assert all(market == 2 for _, _, _, market in plan)

    # 只有一个市场有成交时,不受 share 影响
    plan = plan_new_offers(623, {2: [], 7: bands[7]}, 0.05, dict(CFG, fast_fill_share=0.5))
    assert all(market == 7 for _, _, _, market in plan)
    plan = plan_new_offers(623, {2: bands[2], 7: []}, 0.05, dict(CFG, fast_fill_share=0.5))
    assert all(market == 2 for _, _, _, market in plan)


def test_should_switch_to_short_after_idle():
    bands = {2: [0.03, 0.032], 7: [0.035, 0.037]}
    assert should_switch_to_short(44, 7, bands, CFG) is False
    assert should_switch_to_short(45, 7, bands, CFG) is True
    assert should_switch_to_short(100, 2, bands, CFG) is False          # 已在短天期
    assert should_switch_to_short(100, 7, {2: [], 7: bands[7]}, CFG) is False  # 短天期无成交
    assert should_switch_to_short(100, 7, bands, dict(CFG, switch_to_short_after_minutes=0)) is False
    assert restore_long_market(2, bands, dict(CFG, switch_to_short_after_minutes=0)) == 7
    assert restore_long_market(7, bands, dict(CFG, switch_to_short_after_minutes=0)) is None
    assert restore_long_market(2, bands, CFG) is None  # switch 仍开启时不拉回
    assert short_market(bands) == 2
    assert short_market({2: [], 7: bands[7]}) == 7
    assert short_market({2: [], 7: []}) is None


def test_choose_pricing_bands_never_falls_back_to_empty_book_path():
    fresh = {2: [0.0339, 0.0366, 0.0381], 7: [0.0339, 0.0366, 0.0381]}
    cached = {2: [0.0340, 0.0360], 7: [0.0350, 0.0370]}
    bands, mode = choose_pricing_bands(fresh, cached)
    assert mode == "fresh" and bands[7][-1] == 0.0381
    bands, mode = choose_pricing_bands(None, cached)
    assert mode == "cached" and bands == cached and bands is not cached  # copy
    bands, mode = choose_pricing_bands({2: [], 7: []}, cached)
    assert mode == "cached" and bands[2] == [0.0340, 0.0360]
    bands, mode = choose_pricing_bands(None, None)
    assert mode == "none" and bands == {}
    bands, mode = choose_pricing_bands({2: [], 7: []}, {2: [], 7: []})
    assert mode == "none" and bands == {}


def test_remember_bands_keeps_last_good_snapshot():
    _BANDS_CACHE.clear()
    remember_bands("fUST", {2: [], 7: []})
    assert "fUST" not in _BANDS_CACHE
    remember_bands("fUST", {2: [0.03], 7: [0.0366]})
    assert _BANDS_CACHE["fUST"][7] == [0.0366]
    remember_bands("fUST", {2: [0.031], 7: [0.037]})
    assert _BANDS_CACHE["fUST"][7] == [0.037]
    # empty refresh must not wipe the last good snapshot
    remember_bands("fUST", {2: [], 7: []})
    assert _BANDS_CACHE["fUST"][7] == [0.037]


def test_should_consolidate_dust_rate_limit_and_age_gate():
    """零头并单:须达 min_dust(默认 5)且不足最小额;默认至少隔 45 分钟。"""
    from lending.bot import (
        dust_interval_seconds,
        min_dust_consolidate_size,
        should_consolidate_dust,
    )

    assert dust_interval_seconds({}) == 45 * 60
    assert dust_interval_seconds({"consolidate_dust_minutes": 30}) == 30 * 60
    assert dust_interval_seconds({"consolidate_dust_minutes": 0}) == 0
    assert min_dust_consolidate_size({}) == 5.0
    assert min_dust_consolidate_size({"min_dust_consolidate_size": 8}) == 8.0

    now = 1_000_000.0
    # 正常触发:有够门槛的零头、有挂单、已过间隔(默认 min_dust=5)
    assert should_consolidate_dust(9.5, 150, True, True, now - 45 * 60, now, 45 * 60) is True
    # 取整残留 < 5 → 永不并(这就是实盘 0.0023/0.01 打回 FRR 的根因)
    assert should_consolidate_dust(0.0023, 150, True, True, now - 45 * 60, now, 45 * 60) is False
    assert should_consolidate_dust(0.01, 150, True, True, now - 45 * 60, now, 45 * 60) is False
    assert should_consolidate_dust(4.99, 150, True, True, now - 45 * 60, now, 45 * 60) is False
    # 刚好 5 → 可并
    assert should_consolidate_dust(5.0, 150, True, True, now - 45 * 60, now, 45 * 60) is True
    # 间隔未到 → 不撤
    assert should_consolidate_dust(9.5, 150, True, True, now - 10 * 60, now, 45 * 60) is False
    # 尚未启动计时(last_ts=0) → 不撤(由呼叫端先写入 LAST_DUST_AT)
    assert should_consolidate_dust(9.5, 150, True, True, 0.0, now, 45 * 60) is False
    # 可用余额已够最小额 → 不并
    assert should_consolidate_dust(200, 150, True, True, now - 45 * 60, now, 45 * 60) is False
    # 无挂单 / 关闭 → 不并
    assert should_consolidate_dust(9.5, 150, False, True, now - 45 * 60, now, 45 * 60) is False
    assert should_consolidate_dust(9.5, 150, True, False, now - 45 * 60, now, 45 * 60) is False
    # interval<=0 保持旧的「每轮都并」行为(但仍须 >= min_dust)
    assert should_consolidate_dust(9.5, 150, True, True, now - 1, now, 0) is True
    assert should_consolidate_dust(0.01, 150, True, True, now - 1, now, 0) is False


# ---- 清算价算法(有量成交 + 订单簿,0.03 下限,衰减不砍到底) ----
from lending.pricing import (
    best_lend_bid,
    clearing_rate,
    destination_rate,
    hang_bid_rate,
    meaningful_fill_high,
    offer_target,
    parse_funding_book,
    period_fills,
    preferred_hang_rate,
    should_close_unused_loan,
    solid_borrow_rate,
)

CLR = dict(CFG,
    min_daily_rate_pct=0.0322, start_percentile=90, floor_percentile=40,
    decay_minutes=90, switch_to_short_after_minutes=0, fast_fill_share=0,
    band_hours=1,
)


def _fills(pairs, now=1_000_000_000):
    """pairs: (rate_pct, amount, age_minutes_ago)"""
    out = []
    for rate, amount, ago in pairs:
        out.append((rate, amount, now - ago * 60_000))
    return out, now


def test_weak_tape_cannot_go_below_user_floor():
    fills, now = _fills([(0.0197, 3000, 3), (0.0200, 5000, 2), (0.0201, 2000, 1)])
    clearing = clearing_rate(fills, [], CLR, now_ms=now)
    assert clearing is not None and 0.0195 <= clearing <= 0.0202
    assert abs(destination_rate(clearing, CLR) - 0.0322) < 1e-9
    assert abs(offer_target(0.0322, 0, clearing, CLR) - 0.0322) < 1e-9
    assert abs(offer_target(0.0322, 90, clearing, CLR) - 0.0322) < 1e-9
    plan = plan_new_offers(2000, {30: [0.02]}, 0.05, CLR, clearing_by_market={30: clearing})
    assert plan and all(market == 30 and period == 30 and abs(rate - 0.0322) < 1e-9 for _, rate, period, market in plan)


def test_strong_tape_does_not_raise_above_floor_without_preferred():
    fills, now = _fills([(0.0360, 2000, 8), (0.0370, 4000, 4), (0.0376, 3000, 1)])
    clearing = clearing_rate(fills, [], CLR, now_ms=now)
    assert clearing is not None and clearing >= 0.0370
    # 无 preferred 时新单挂在 min_daily,不追高 tape
    dest = destination_rate(clearing, CLR)
    assert abs(dest - 0.0322) < 1e-12
    pref_cfg = dict(CLR, preferred_daily_rate_pct=0.0376)
    dest2 = destination_rate(clearing, pref_cfg)
    assert abs(dest2 - 0.0376) < 1e-12


def test_stale_high_tail_ignored_after_break():
    # 50 分钟前还有 0.0379,近 20 分钟只在 0.020 成交 — 高尾不能再用
    fills, now = _fills([
        (0.0379, 8000, 50),
        (0.0379, 2000, 45),
        (0.0198, 4000, 12),
        (0.0200, 6000, 5),
        (0.0201, 3000, 2),
    ])
    high = meaningful_fill_high(fills, CLR, now_ms=now)
    assert high is not None and high <= 0.0202
    assert high < 0.03
    clearing = clearing_rate(fills, [], CLR, now_ms=now)
    assert clearing <= 0.0202
    assert abs(destination_rate(clearing, CLR) - 0.0322) < 1e-9


def test_offers_step_down_not_instant_dump():
    clearing = 0.020
    floor = 0.0322
    cfg = dict(CLR, rate_step_pct=0.001, rate_step_minutes=120)
    # 刚挂在 0.037:年龄 0 不降;2 小时后降一档 0.001
    assert abs(offer_target(0.037, 0, clearing, cfg) - 0.037) < 1e-9
    assert abs(offer_target(0.037, 119, clearing, cfg, current_rate=0.037) - 0.037) < 1e-9
    assert abs(offer_target(0.037, 120, clearing, cfg, current_rate=0.037) - 0.036) < 1e-9
    # 单次最多降 0.001:即使年龄很长,相对 current_rate 只砍一档
    assert abs(offer_target(0.037, 10_000, clearing, cfg, current_rate=0.037) - 0.036) < 1e-9
    # 最终不低于下限
    r = 0.037
    for age in (0, 120, 240, 360, 480, 600):
        r = offer_target(0.037, age, clearing, cfg, current_rate=r)
        assert r >= floor - 1e-12


def test_cheap_outlier_prints_do_not_set_clearing():
    # 大量成交在 0.020,夹杂吃掉廉价残留的 0.013/0.0146
    fills, now = _fills([
        (0.0130, 200, 8),
        (0.0146, 350, 6),
        (0.0198, 4000, 5),
        (0.0200, 8000, 3),
        (0.0201, 2500, 1),
    ])
    high = meaningful_fill_high(fills, CLR, now_ms=now)
    assert high is not None and high >= 0.0198
    assert high < 0.013 + 0.005 or high >= 0.0197  # not the leftovers
    assert high >= 0.0197
    # 订单簿上廉价、但量很大的 7 天借款档也不能把清算价拉下去
    book_asks = [(0.01011, 144217.0), (0.012, 500.0)]
    clearing = clearing_rate(fills, book_asks, CLR, now_ms=now)
    assert clearing is not None and clearing >= 0.0197
    assert solid_borrow_rate(book_asks, fills, CLR) is None


def test_plan_new_offers_stays_on_max_period_when_switch_off():
    # clearing_by_market 以 MAX_PERIOD_DAYS 为键时强制走最长天期
    plan = plan_new_offers(2000, {2: [0.02, 0.021], 30: []}, 0.05, CLR,
                           clearing_by_market={30: 0.020})
    assert plan and all(market == 30 and period == 30 for _, rate, period, market in plan)
    # CLR 无 preferred 时 destination=min_daily 0.0322
    assert all(abs(rate - 0.0322) < 1e-9 for _, rate, _, _ in plan)


def test_parse_funding_book_splits_bid_ask():
    raw = [
        [0.000301, 7, 5, 16000],      # 放贷挂单 0.0301
        [0.000200, 7, 1, -5000],     # 借款 0.0200
        [0.000200, 2, 1, -8000],     # 2 天,应忽略
    ]
    bids, asks = parse_funding_book(raw, 7)
    assert bids == [(0.0301, 16000)]
    assert asks[0][0] == 0.02 and asks[0][1] == 5000


def test_should_close_only_unused_loans_below_floor():
    floor = 0.0322
    # 未使用的 0.03(含两笔 2 天)要收回,按新下限重挂 7 天
    assert should_close_unused_loan(False, 0.03, floor) is True
    assert should_close_unused_loan(False, 0.03219, floor) is True
    # 已达到或超过下限的未使用贷款不动
    assert should_close_unused_loan(False, 0.0322, floor) is False
    assert should_close_unused_loan(False, 0.037, floor) is False
    # 已使用的 credits 一律不动(120 天与 0.022317 的 7 天单)
    assert should_close_unused_loan(True, 0.03066995890410959, floor) is False
    assert should_close_unused_loan(True, 0.022317, floor) is False
    assert should_close_unused_loan(True, 0.03, floor) is False


def test_clearing_capped_at_live_best_bid():
    """1h 最高成交若高于现时最佳 bid,挂单目标封顶在 bid(略微 undercut),不再卡在卖不掉的高价。"""
    fills, now = _fills([(0.0360, 2000, 8), (0.0369, 4000, 4), (0.0369, 3000, 1)])
    bids = [(0.036675, 5246.0), (0.0341, 160.0)]
    # 无 bid 时仍会跟到接近 0.0369
    uncapped = clearing_rate(fills, [], CLR, now_ms=now, book_bids=None)
    assert uncapped is not None and uncapped >= 0.0368
    capped = clearing_rate(fills, [], CLR, now_ms=now, book_bids=bids)
    assert capped is not None
    assert capped <= 0.036675
    assert abs(capped - hang_bid_rate(0.036675, CLR)) < 1e-12
    dest = destination_rate(capped, CLR)
    # 无 preferred:新单落在下限,不追 capped bid
    assert abs(dest - 0.0322) < 1e-12
    pref_cfg = dict(CLR, preferred_daily_rate_pct=0.036)
    dest_p = destination_rate(capped, pref_cfg)
    assert abs(dest_p - hang_bid_rate(0.036675, CLR)) < 1e-9 or dest_p <= 0.036


def test_stale_1h_high_ignored_when_above_bid():
    fills, now = _fills([
        (0.0369, 5000, 25),  # 窗口内还有量,但已高于现时 bid
        (0.0350, 230, 10),
        (0.0337, 150, 5),
    ])
    bids = [(0.036675, 2980.0)]
    high = meaningful_fill_high(fills, CLR, now_ms=now)
    assert high is not None and high >= 0.0368  # 成交高点仍看见 0.0369
    clearing = clearing_rate(fills, [], CLR, now_ms=now, book_bids=bids)
    assert clearing is not None and clearing <= 0.036675
    assert clearing < high


def test_no_instant_dump_when_offer_above_best_bid():
    """高于最佳 bid 也不一轮砍到清算价,只按 0.001 / 2h 阶梯降。"""
    bid = 0.036675
    clearing = hang_bid_rate(bid, CLR)
    cfg = dict(CLR, rate_step_pct=0.001, rate_step_minutes=120)
    assert abs(offer_target(0.0369, 0, clearing, cfg, best_bid=bid, current_rate=0.0369) - 0.0369) < 1e-12
    assert abs(offer_target(0.0369, 120, clearing, cfg, best_bid=bid, current_rate=0.0369) - 0.0359) < 1e-12
    soft = offer_target(0.0366, 0, 0.020, cfg, best_bid=bid, current_rate=0.0366)
    assert abs(soft - 0.0366) < 1e-12


def test_floor_still_applied_last_with_bid_cap():
    fills, now = _fills([(0.0197, 3000, 3), (0.0200, 5000, 2)])
    bids = [(0.0210, 5000.0)]
    clearing = clearing_rate(fills, [], CLR, now_ms=now, book_bids=bids)
    assert clearing is not None and clearing <= 0.0210
    assert abs(destination_rate(clearing, CLR) - 0.0322) < 1e-9
    fills2, now2 = _fills([(0.0400, 5000, 2)])
    bids2 = [(0.036675, 3000.0)]
    c2 = clearing_rate(fills2, [], CLR, now_ms=now2, book_bids=bids2)
    # 无 preferred 不追高
    assert abs(destination_rate(c2, CLR) - 0.0322) < 1e-12


def test_api_failure_guard_no_book_only_crash():
    """成交失败时呼叫端不传入簿;clearing_rate 在无成交+无簿时回 None,destination 落在下限。"""
    assert clearing_rate([], None, CLR, now_ms=1_000_000_000) is None
    assert clearing_rate([], [], CLR, now_ms=1_000_000_000, book_bids=[]) is None
    # 即便误传入廉价簿,没有成交时也不该只靠廉价 ask 定价;bid 可提供上限参考但
    # 呼叫端在成交失败时根本不会走到这里。有 bid 无成交时允许用 bid(成交 API 已成功)。
    # 无成交中枢时 solid_borrow 无法判断「廉价残留」,有深度就会返回;呼叫端成交失败时不传簿
    assert solid_borrow_rate([(0.01011, 144217.0)], [(0.0200, 5000, 1_000_000_000)], CLR) is None
    assert best_lend_bid([(0.036675, 5246.0)], CLR) == 0.036675
    # 成交成功但无 meaningful fill、只有 bid → 用 hang_bid
    c = clearing_rate([], [], CLR, now_ms=1_000_000_000, book_bids=[(0.036675, 5246.0)])
    assert abs(c - hang_bid_rate(0.036675, CLR)) < 1e-12



PREF = dict(CLR, preferred_daily_rate_pct=0.035)


def test_preferred_hang_caps_above_035_even_if_bid_is_higher():
    """用户要挂 0.035,不再跟着 0.0367/0.0369 的最佳 bid 往上挂。"""
    assert preferred_hang_rate(PREF) == 0.035
    assert preferred_hang_rate(CLR) is None
    fills, now = _fills([(0.0360, 2000, 8), (0.0369, 4000, 4), (0.0369, 3000, 1)])
    bids = [(0.0369, 759.0), (0.0367, 2023.24)]
    clearing = clearing_rate(fills, [], PREF, now_ms=now, book_bids=bids)
    assert clearing is not None and clearing > 0.035  # 市价/bid 仍高于偏好
    dest = destination_rate(clearing, PREF)
    assert abs(dest - 0.035) < 1e-12
    plan = plan_new_offers(2023.24, {30: [0.0367, 0.0369]}, 0.05, PREF, clearing_by_market={30: clearing})
    assert plan and all(abs(rate - 0.035) < 1e-12 and market == 30 and period == 30
                        for _, rate, period, market in plan)


def test_preferred_hang_ignores_low_bid_for_starting_price():
    """起始挂牌价 FRR/偏好,不因低 bid 一轮砸下去;清算价仍可被 bid 封顶。"""
    fills, now = _fills([(0.0340, 3000, 3), (0.0342, 2000, 1)])
    bids = [(0.0340, 5000.0)]
    clearing = clearing_rate(fills, [], PREF, now_ms=now, book_bids=bids)
    assert clearing is not None
    assert clearing <= 0.0340
    dest = destination_rate(clearing, PREF)  # 年龄 0 → 偏好 0.035
    assert abs(dest - 0.035) < 1e-12


def test_preferred_floor_still_applied_last():
    fills, now = _fills([(0.0197, 3000, 3), (0.0200, 5000, 2)])
    bids = [(0.0210, 5000.0)]
    clearing = clearing_rate(fills, [], PREF, now_ms=now, book_bids=bids)
    # 新单挂偏好,不跟低清算价
    assert abs(destination_rate(clearing, PREF) - 0.035) < 1e-12
    assert abs(destination_rate(None, PREF) - 0.035) < 1e-12
    assert abs(destination_rate(None, CLR) - 0.0322) < 1e-12


def test_step_down_from_start_not_linear_dump():
    """从出生价按 2 小时 / 0.001 降,不一轮砍到下限。"""
    cfg = dict(PREF, rate_step_pct=0.001, rate_step_minutes=120)
    # start_rate 是出生价;年龄 0 保持
    assert abs(offer_target(0.035, 0, 0.020, cfg, current_rate=0.035) - 0.035) < 1e-12
    assert abs(offer_target(0.035, 120, 0.020, cfg, current_rate=0.035) - 0.034) < 1e-12
    assert abs(offer_target(0.035, 240, 0.020, cfg, current_rate=0.034) - 0.033) < 1e-12
    # 不低于 CLR 下限 0.0322
    r = 0.035
    for age in range(0, 1200, 120):
        r = offer_target(0.035, age, 0.020, cfg, current_rate=r)
        assert r >= 0.0322 - 1e-12


# ---- 牌价 FRR 起始 + 0.026/0.025 阶梯下限 ----
STEP = dict(CFG, min_daily_rate_pct=0.026, absolute_min_daily_rate_pct=0.025,
            preferred_daily_rate_pct=0.03335013698630137,  # 例: FRR×100
            floor_hold_minutes=1440, rate_step_pct=0.001, rate_step_minutes=120)


def test_new_offers_start_at_frr_not_below_floor():
    plan = plan_new_offers(2000, {30: [0.013, 0.014]}, 0.05, STEP,
                           clearing_by_market={30: 0.0133})
    assert plan and all(abs(rate - 0.03335013698630137) < 1e-12 for _, rate, _, _ in plan)
    assert all(period == 30 and market == 30 for _, _, period, market in plan)
    # FRR 低于 0.026 时起始抬到 0.026
    low = dict(STEP, preferred_daily_rate_pct=0.020)
    assert abs(destination_rate(0.013, low) - 0.026) < 1e-12


def test_step_schedule_from_frr_every_two_hours():
    start = 0.03335013698630137
    assert abs(offer_target(start, 0, 0.013, STEP, current_rate=start) - start) < 1e-12
    assert abs(offer_target(start, 120, 0.013, STEP, current_rate=start) - (start - 0.001)) < 1e-12
    assert abs(offer_target(start, 240, 0.013, STEP, current_rate=start - 0.001) - (start - 0.002)) < 1e-12
    # 走过多档后停在 0.026,不跳到 0.025
    r = start
    for age in range(0, 120 * 20, 120):
        r = offer_target(start, age, 0.013, STEP, current_rate=r, floor_idle_minutes=0)
    assert abs(r - 0.026) < 1e-12


def test_at_026_under_24h_cannot_go_to_025():
    for floor_idle in (0, 60, 600, 1439):
        t = offer_target(0.026, 10_000, 0.0133, STEP, current_rate=0.026,
                         floor_idle_minutes=floor_idle)
        assert abs(t - 0.026) < 1e-12, floor_idle


def test_at_026_over_24h_one_step_to_025_never_lower():
    t = offer_target(0.026, 10_000, 0.0133, STEP, current_rate=0.026,
                     floor_idle_minutes=1440)
    assert abs(t - 0.025) < 1e-12
    t = offer_target(0.025, 20_000, 0.0133, STEP, current_rate=0.025,
                     floor_idle_minutes=10_000)
    assert abs(t - 0.025) < 1e-12  # 绝不低于 0.025,不会到 0.013


def test_destination_caps_at_preferred_not_tape_high():
    assert abs(destination_rate(0.040, STEP) - 0.03335013698630137) < 1e-12
    assert abs(destination_rate(None, STEP) - 0.03335013698630137) < 1e-12


def test_floor_hold_disabled_when_zero():
    cfg = dict(STEP, floor_hold_minutes=0)
    t = offer_target(0.026, 5000, 0.0133, cfg, current_rate=0.026, floor_idle_minutes=5000)
    assert abs(t - 0.026) < 1e-12


def test_plan_new_offers_period_follows_submitted_rate_bands():
    """新单天期跟随实际挂出的利率(FRR 阶梯)。"""
    base = dict(STEP, switch_to_short_after_minutes=0, max_period_days=120)
    for rate, want in [(0.08, 120), (0.07, 120), (0.0699, 120), (0.046, 120), (0.0459, 120), (0.045, 120), (0.036, 120),
                       (0.0359, 120), (0.03335, 120), (0.0300001, 120), (0.03, 120), (0.0299, 2), (0.029, 2), (0.028999, 2), (0.026, 2),
                       (0.0259, 2), (0.025, 2), (0.024, 2), (0.0239, 2), (0.02, 2)]:
        cfg = dict(base, preferred_daily_rate_pct=rate, min_daily_rate_pct=0.0,
                   absolute_min_daily_rate_pct=0.0)
        plan = plan_new_offers(2000, {30: [0.013]}, 0.05, cfg, clearing_by_market={30: 0.013})
        assert plan, rate
        for _, r, period, _ in plan:
            assert abs(r - rate) < 1e-12, (rate, r)
            assert period == want, (rate, r, period)
