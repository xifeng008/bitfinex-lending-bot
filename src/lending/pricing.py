#!/usr/bin/env python3
"""挂单定价纯函数(无网络 I/O)。

供 bot.py 编排、backtest.py 回测、test_bot.py 单元测试共用。
"""
from __future__ import annotations

import math
import random
from decimal import Decimal, ROUND_FLOOR

from lending.bfx import MAX_PERIOD_DAYS, MIN_PERIOD_DAYS, REFERENCE_PERIOD_DAYS, PT_AMOUNT, PT_MTS, PT_PERIOD, PT_RATE

def clamp_period(days) -> int:
    """天期硬性限制在 [MIN_PERIOD_DAYS, MAX_PERIOD_DAYS],config 设错也不会超过上限。"""
    try:
        days = int(days)
    except (TypeError, ValueError):
        days = MIN_PERIOD_DAYS
    return max(MIN_PERIOD_DAYS, min(MAX_PERIOD_DAYS, days))


def percentile(sorted_rates: list[float], q: float) -> float:
    """已排序利率序列的第 q 分位(每笔成交一票,不以金额加权,免得单笔巨量主导)。"""
    if not sorted_rates:
        return 0.0
    q = max(0.0, min(100.0, q))
    return sorted_rates[min(len(sorted_rates) - 1, int(len(sorted_rates) * q / 100))]


def group_rates(trades: list, periods: tuple[int, ...]) -> dict[int, list[float]]:
    """把公开成交依天期分组,回传 {天期: 已排序日利率%}。"""
    out: dict[int, list[float]] = {p: [] for p in periods}
    for t in trades:
        try:
            p = int(t[PT_PERIOD])
        except (TypeError, ValueError, IndexError):
            continue
        if p in out and t[PT_RATE]:
            out[p].append(abs(float(t[PT_RATE])) * 100)
    for p in out:
        out[p].sort()
    return out


def decayed_percentile(start_q: float, floor_q: float, decay_minutes: float, age_minutes: float) -> float:
    """挂单刚送出时用 start_q 分位,随年龄线性降到 floor_q;decay_minutes<=0 表示不递减。"""
    if decay_minutes <= 0 or age_minutes <= 0:
        return start_q
    return start_q - (start_q - floor_q) * min(1.0, age_minutes / decay_minutes)


def target_rate(rates: list[float], cfg: dict, age_minutes: float, rung: int = 0) -> float:
    """某市场(已排序成交利率)上,年龄 age_minutes、第 rung 层挂单的目标日利率%。

    rung_spread_percentile 为非负「向下」分位间距:后续阶梯比起始分位更低、更好成交,
    并夹在 [floor_percentile, 99]。例如 start=80、spread=5、floor=40 → 约 80/75/70/65。
    定价顺序:分位目标 → 封顶在成交带最高价(max(rates)) → 再与 min_daily_rate_pct 取较高者。
    向上跟市、不超过即时成交带;向下不低于用户选定的下限。弱带时仍按 min_daily 挂出,
    不会被带顶压到下限以下。
    """
    floor_q = float(cfg.get("floor_percentile", 40))
    q = decayed_percentile(float(cfg.get("start_percentile", 80)),
                           floor_q,
                           float(cfg.get("decay_minutes", 90)), age_minutes)
    spread = max(0.0, float(cfg.get("rung_spread_percentile", 0)))
    q = max(floor_q, min(99.0, q - rung * spread))
    rate = percentile(rates, q)
    if rates:
        rate = min(rate, max(rates))
    rate = max(rate, float(cfg.get("min_daily_rate_pct", 0.0)))
    preferred = preferred_hang_rate(cfg)
    if preferred is not None:
        rate = min(rate, max(preferred, float(cfg.get("min_daily_rate_pct", 0.0))))
    return rate


def split_amount(available: float, cfg: dict) -> list[float]:
    """把可用资金等分成多笔,每笔介于 [min_offer_size, max_offer_size],金额截到分为止。

    num_ladder_steps<=1 时按约 max_offer_size 拆(用户规则约 500):n=ceil(available/max_size),
    避免 steps=4 把 700 拆成四笔 ~175。steps>1 时保留旧 ladder 行为。
    每笔仍 >= min_offer_size(Bitfinex 最少 150)。金额一律无条件舍去到 0.01。
    """
    min_size = float(cfg.get("min_offer_size", 150))
    max_size = float(cfg.get("max_offer_size", 0)) or None
    steps = max(1, int(cfg.get("num_ladder_steps", 4)))
    if available < min_size:
        return []
    n_by_max = math.ceil(available / max_size) if max_size else 1
    if steps <= 1:
        n = max(1, n_by_max)
    else:
        n = min(steps, int(available // min_size))
        if max_size:
            n = max(n, n_by_max)
    n = max(1, min(n, int(available // min_size)))
    chunk = math.floor(available / n * 100) / 100
    return [chunk] * n if chunk >= min_size else []


# 用户规则(2027-01-02):天期按挂单自己的日利率%分 2 档
PERIOD_LONG_FROM_PCT = 0.030   # >= 0.030%/日(含刚好 0.030)→ 120 天;< 0.030%/日 → 2 天
PERIOD_LONG_ABOVE_PCT = PERIOD_LONG_FROM_PCT  # 兼容旧名
PERIOD_BAND_120_PCT = PERIOD_LONG_ABOVE_PCT  # 兼容旧名
PERIOD_BAND_60_PCT = 0.036    # 兼容旧名,不再用于天期分档
PERIOD_BAND_30_PCT = PERIOD_LONG_ABOVE_PCT  # 兼容旧名
PERIOD_BAND_3_PCT = 0.026     # 兼容旧名,不再用于天期分档
PERIOD_BAND_4_PCT = PERIOD_BAND_3_PCT      # 兼容旧名
PERIOD_BAND_LONG_PCT = PERIOD_BAND_30_PCT  # 兼容旧名
PERIOD_BAND_MID_PCT = PERIOD_BAND_3_PCT    # 兼容旧名
_BAND_EPS = 1e-9              # 浮点误差容忍,避免 0.0289999999 被判到下一档


def period_for_rate(rate_pct: float) -> int:
    """按挂单自身日利率%(每日)决定天期:>=0.030(含刚好 0.030)→ 120;<0.030 → 2。"""
    rate = float(rate_pct)
    if rate + _BAND_EPS >= PERIOD_LONG_FROM_PCT:
        return MAX_PERIOD_DAYS
    return MIN_PERIOD_DAYS


def pick_period(rate_pct: float, market: int, spike_rate_pct: float, cfg: dict) -> int:
    """天期按挂单自己的日利率分档(period_for_rate),再封顶在 max_period_days。

    market / spike_rate_pct 保留以兼容既有调用,不再决定天期。
    """
    days = period_for_rate(rate_pct)
    max_days = clamp_period(cfg.get("max_period_days", MAX_PERIOD_DAYS))
    return clamp_period(min(days, max_days))


def short_market(bands: dict[int, list[float]]) -> int | None:
    """有成交的最短天期市场;通常是 2。都没有成交则 None。"""
    active = [m for m, rates in bands.items() if rates]
    if not active:
        return None
    return MIN_PERIOD_DAYS if MIN_PERIOD_DAYS in active else min(active)


def should_switch_to_short(age_minutes: float, market: int, bands: dict[int, list[float]],
                           cfg: dict) -> bool:
    """长天期挂单闲置够久、且短天期市场有成交时,改挂短天期回收资金。

    门槛看 switch_to_short_after_minutes(默认 45);<=0 表示关闭。已在短天期、或短天期
    没有成交时不切换,继续走原市场的递减重挂。
    """
    threshold = float(cfg.get("switch_to_short_after_minutes", 45))
    if threshold <= 0 or age_minutes < threshold:
        return False
    short = short_market(bands)
    if short is None or market <= short:
        return False
    return True


def restore_long_market(market: int, bands: dict[int, list[float]], cfg: dict) -> int | None:
    """switch_to_short 关闭时,把仍停在短天期的未成交单拉回有成交的最长天期市场。

    返回目标市场天期;不需要拉回时返回 None。这样不会继续用 2 天期便宜带定价。
    """
    if float(cfg.get("switch_to_short_after_minutes", 45)) > 0:
        return None
    longer = [m for m, rates in bands.items() if rates and m > market]
    if not longer:
        return None
    return max(longer)


def plan_new_offers(available: float, bands: dict[int, list[float]], spike_rate_pct: float,
                    cfg: dict, clearing_by_market: dict[int, float] | None = None,
                    ) -> list[tuple[float, float, int, int]]:
    """新资金的挂单计划:[(金额, 日利率%, 天期, 定价市场), ...]。

    多个市场都有成交时,按 fast_fill_share(默认 0)把约 share 比例的新资金挂到较短天期
    市场(通常 2 天),其余挂到目标价较高的市场(通常 7 天)。share=0 时每笔都挑目标价
    最高的市场;share=1 时全部走短天期。只有一个市场有成交时,行为与旧版相同。
    若传入 clearing_by_market,利率改用该市场清算价与用户下限(destination_rate),
    不再用成交带分位。
    """
    amounts = split_amount(available, cfg)
    active = {market: rates for market, rates in bands.items() if rates}
    # 关闭短天期切换时,有清算/下限就强制走 7 天,即使 7 天带暂时为空
    if (clearing_by_market is not None and REFERENCE_PERIOD_DAYS in clearing_by_market
            and float(cfg.get("switch_to_short_after_minutes", 45)) <= 0
            and float(cfg.get("fast_fill_share", 0)) <= 0):
        dest = destination_rate(clearing_by_market.get(REFERENCE_PERIOD_DAYS), cfg)
        active[REFERENCE_PERIOD_DAYS] = active.get(REFERENCE_PERIOD_DAYS) or [dest]
    if not amounts or not active:
        return []

    share = max(0.0, min(1.0, float(cfg.get("fast_fill_share", 0))))
    short = short_market(active)
    assert short is not None  # active 非空

    def highest_market(rung: int) -> int:
        if clearing_by_market:
            return max(active, key=lambda m: destination_rate(clearing_by_market.get(m), cfg) if m in clearing_by_market else target_rate(active[m], cfg, 0.0, rung))
        return max(active, key=lambda m: target_rate(active[m], cfg, 0.0, rung))

    total = sum(amounts)
    fast_budget = total * share
    fast_allocated = 0.0
    plan: list[tuple[float, float, int, int]] = []

    for rung, amount in enumerate(amounts):
        if (clearing_by_market is not None and REFERENCE_PERIOD_DAYS in clearing_by_market
                and float(cfg.get("switch_to_short_after_minutes", 45)) <= 0
                and share <= 0 and REFERENCE_PERIOD_DAYS in active):
            market = REFERENCE_PERIOD_DAYS
        elif len(active) == 1 or share <= 0:
            market = highest_market(rung)
        elif share >= 1:
            market = short
        elif fast_allocated < fast_budget:
            market = short
            fast_allocated += amount
        else:
            market = highest_market(rung)

        if clearing_by_market and market in clearing_by_market:
            rate = destination_rate(clearing_by_market[market], cfg)
        else:
            rate = target_rate(active[market], cfg, 0.0, rung)
        plan.append((amount, rate, pick_period(rate, market, spike_rate_pct, cfg), market))
    return plan


# 进程内上一份「真的成交过」的利率带。长跑模式下跨轮保留,成交 API 挂掉时用来定价,
# 并禁止本轮向下重挂,避免 Cloudflare 502 之类把挂单砸到订单簿最低价。
_BANDS_CACHE: dict[str, dict[int, list[float]]] = {}


def choose_pricing_bands(
    fresh: dict[int, list[float]] | None,
    cached: dict[int, list[float]] | None,
) -> tuple[dict[int, list[float]], str]:
    """挑选本轮定价用的成交带。

    回传 (bands, mode):
      - fresh: 本轮成交 API 成功,可依年龄递减重挂
      - cached: 成交暂时取不到,沿用进程内上一份;既有挂单仍按时间阶梯降价
      - none: 既无新资料也无缓存;既有挂单仍按时间阶梯降价,不依行情/订单簿定价
    刻意没有订单簿退回路径。
    """
    if fresh is not None and any(fresh.values()):
        return fresh, "fresh"
    if cached is not None and any(cached.values()):
        return {p: list(r) for p, r in cached.items()}, "cached"
    return {}, "none"


def remember_bands(symbol: str, bands: dict[int, list[float]]) -> None:
    if any(bands.values()):
        _BANDS_CACHE[symbol] = {p: list(r) for p, r in bands.items()}

# ----------------------------------------------------------------------------
# 清算价:有量成交 + 7 天期最佳放贷 bid 封顶,忽略廉价残留与无量高尾
# ----------------------------------------------------------------------------
# 成交:(日利率%, 金额, 时间戳 ms)
Fill = tuple[float, float, float]
# 订单簿档:(日利率%, 深度金额)
BookLevel = tuple[float, float]


def period_fills(trades: list, periods: tuple[int, ...],
                 now_ms: float | None = None, window_ms: float | None = None,
                 ) -> dict[int, list[Fill]]:
    """把公开成交整理成 {天期: [(日利率%, 金额, mts), ...]}。"""
    out: dict[int, list[Fill]] = {p: [] for p in periods}
    for t in trades:
        try:
            p = int(t[PT_PERIOD])
            rate = abs(float(t[PT_RATE])) * 100
            amount = abs(float(t[PT_AMOUNT]))
            mts = float(t[PT_MTS])
        except (TypeError, ValueError, IndexError):
            continue
        if p not in out or not rate or amount <= 0:
            continue
        if window_ms is not None and now_ms is not None and mts < now_ms - window_ms:
            continue
        out[p].append((rate, amount, mts))
    return out


def volume_weighted_median(fills: list[Fill]) -> float | None:
    if not fills:
        return None
    items = sorted(fills, key=lambda x: x[0])
    half = sum(a for _, a, _ in items) / 2.0
    acc = 0.0
    for rate, amount, _ in items:
        acc += amount
        if acc >= half:
            return rate
    return items[-1][0]


def _bucket_rate(rate_pct: float, step: float = 0.0001) -> float:
    return round(round(rate_pct / step) * step, 6)


def meaningful_fill_high(fills: list[Fill], cfg: dict, now_ms: float | None = None) -> float | None:
    """最近窗口里「真正有量」的最高成交利率。

    丢掉:廉价残留成交(明显低于成交量加权中位)、成交量太小的价位、
    以及只在较旧时段出现、近 clearing_live_minutes 分钟已无量的高尾。
    """
    if not fills:
        return None
    min_vol = float(cfg.get("clearing_min_volume", 500))
    share = float(cfg.get("clearing_min_volume_share", 0.05))
    live_min = float(cfg.get("clearing_live_minutes", 20))
    outlier = float(cfg.get("clearing_outlier_below", 0.15))
    now = now_ms if now_ms is not None else max(mts for *_, mts in fills)

    median = volume_weighted_median(fills)
    core = fills
    if median is not None and outlier > 0:
        floor = median * (1.0 - outlier)
        core = [f for f in fills if f[0] >= floor]
    if not core:
        core = fills

    total = sum(a for _, a, _ in core)
    if total <= 0:
        return None
    threshold = max(min_vol, total * share)
    buckets: dict[float, float] = {}
    live: dict[float, float] = {}
    live_cut = now - live_min * 60_000
    for rate, amount, mts in core:
        key = _bucket_rate(rate)
        buckets[key] = buckets.get(key, 0.0) + amount
        if mts >= live_cut:
            live[key] = live.get(key, 0.0) + amount

    meaningful = {r for r, vol in buckets.items() if vol + 1e-12 >= threshold}
    if not meaningful:
        # 没有任何价位够量时,退回核心成交里金额最大的桶,仍忽略廉价残留
        meaningful = {max(buckets, key=buckets.get)} if buckets else set()
    live_ok = {r for r in meaningful if live.get(r, 0.0) + 1e-12 >= min(min_vol, threshold)}
    use = live_ok or meaningful  # 近端完全无量时才退回整个窗口的有效价
    if not use:
        return None
    return max(use)


def parse_funding_book(book: list, period: int) -> tuple[list[BookLevel], list[BookLevel]]:
    """拆出指定天期的买/卖档。AMOUNT>0 为放贷挂单(bid),AMOUNT<0 为借款需求(ask)。"""
    bids: list[BookLevel] = []
    asks: list[BookLevel] = []
    if not isinstance(book, list):
        return bids, asks
    for row in book:
        try:
            rate = abs(float(row[0])) * 100
            per = int(row[1])
            amount = float(row[3])
        except (TypeError, ValueError, IndexError):
            continue
        if per != period or not rate:
            continue
        if amount > 0:
            bids.append((rate, amount))
        elif amount < 0:
            asks.append((rate, abs(amount)))
    return bids, asks


def solid_borrow_rate(asks: list[BookLevel], fills: list[Fill], cfg: dict) -> float | None:
    """7 天期借款档里有深度的最高价;远离成交中枢的廉价残留不采用。"""
    min_depth = float(cfg.get("clearing_book_min_depth", 1000))
    outlier = float(cfg.get("clearing_outlier_below", 0.15))
    solid = [r for r, d in asks if d + 1e-12 >= min_depth]
    if not solid:
        return None
    high = max(solid)
    median = volume_weighted_median(fills)
    if median is not None and outlier > 0 and high < median * (1.0 - outlier):
        return None
    return high


def best_lend_bid(bids: list[BookLevel], cfg: dict) -> float | None:
    """7 天期放贷簿(AMOUNT>0)上有真实深度的最高价 = 现时可成交的竞争挂单价。

    借款方会先吃更低的放贷档;挂在这档之上(例如 1h 最高成交 0.0369,而最佳
    bid 只有 0.036675)会一直没人买。深度不足的薄档忽略。
    """
    min_depth = float(cfg.get("clearing_bid_min_depth",
                              cfg.get("clearing_book_min_depth", 1000)))
    solid = [r for r, d in bids if d + 1e-12 >= min_depth]
    if not solid:
        # 没有够深的档时,退回任意有量的最高 bid(仍忽略完全空簿)
        solid = [r for r, d in bids if d > 0]
    if not solid:
        return None
    return max(solid)


def hang_bid_rate(best_bid: float, cfg: dict) -> float:
    """在最佳 bid 上略微让一档,抢队列;undercut 默认 0.000025%/日。"""
    undercut = max(0.0, float(cfg.get("bid_undercut_daily_pct", 0.000025)))
    return max(0.0, best_bid - undercut)


def clearing_rate(fills: list[Fill], book_asks: list[BookLevel] | None,
                  cfg: dict, now_ms: float | None = None,
                  book_bids: list[BookLevel] | None = None) -> float | None:
    """现货可成交清算价:有量成交/借款档,再封顶在 7 天期最佳放贷 bid。

    1 小时成交高点若高于现时最佳 bid,不能拿来挂单(会挂在簿上方卖不掉)。
    廉价借款残留与无量高尾仍忽略。成交 API 失败时不要单独用订单簿砸价
    (由呼叫端保证不传入簿、不算清算)。
    """
    fill_high = meaningful_fill_high(fills, cfg, now_ms=now_ms)
    borrow = solid_borrow_rate(book_asks or [], fills, cfg) if book_asks else None
    raw_candidates = [x for x in (fill_high, borrow) if x is not None]
    raw = max(raw_candidates) if raw_candidates else None
    bid = best_lend_bid(book_bids or [], cfg) if book_bids else None
    if bid is not None:
        capped = hang_bid_rate(bid, cfg)
        if raw is None:
            return capped
        return min(raw, capped)
    return raw


def preferred_hang_rate(cfg: dict) -> float | None:
    """本轮最高/起始挂单价(日利率%)。

    实盘由 bot 每轮写入 preferred_daily_rate_pct = max(FRR×100, min_daily_rate_pct),
    FRR 来自公开 ticker(如 fUST 第一项)。<=0 或未设表示没有偏好封顶。
    """
    raw = cfg.get("preferred_daily_rate_pct")
    if raw is None or raw == "":
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    normal = float(cfg.get("min_daily_rate_pct", 0.0))
    return max(value, normal)


DEFAULT_FLOOR_HOLD_MINUTES = 1440.0  # 24 小时
DEFAULT_RATE_STEP_PCT = 0.001
DEFAULT_RATE_STEP_MINUTES = 120.0  # 每 2 小时降一档


def floor_hold_minutes(cfg: dict) -> float:
    """挂单在正常下限(min_daily_rate_pct)上至少挂满多少分钟,才允许再降一档到绝对下限。

    <=0 表示永不放宽到绝对下限以下的那一档。计时从「到达正常下限」起算,不是从首次挂出起算。
    """
    raw = cfg.get("floor_hold_minutes", DEFAULT_FLOOR_HOLD_MINUTES)
    if raw is None or raw == "":
        return DEFAULT_FLOOR_HOLD_MINUTES
    try:
        return float(raw)
    except (TypeError, ValueError):
        return DEFAULT_FLOOR_HOLD_MINUTES


def rate_step_pct(cfg: dict) -> float:
    """每次降价的日利率步长%(默认 0.001)。单次重挂绝不超过这一档。"""
    raw = cfg.get("rate_step_pct", DEFAULT_RATE_STEP_PCT)
    try:
        step = float(raw)
    except (TypeError, ValueError):
        step = DEFAULT_RATE_STEP_PCT
    return step if step > 0 else DEFAULT_RATE_STEP_PCT


def rate_step_minutes(cfg: dict) -> float:
    """相邻两档之间最少间隔分钟数(默认 120 = 2 小时)。"""
    raw = cfg.get("rate_step_minutes", DEFAULT_RATE_STEP_MINUTES)
    try:
        minutes = float(raw)
    except (TypeError, ValueError):
        minutes = DEFAULT_RATE_STEP_MINUTES
    return minutes if minutes > 0 else DEFAULT_RATE_STEP_MINUTES


def absolute_min_daily_rate(cfg: dict) -> float:
    """绝对日利率下限%。用户规则:永不低于 0.025;旧版 24h 后降到 0.0/跟市已删除。"""
    normal = float(cfg.get("min_daily_rate_pct", 0.0))
    raw = cfg.get("absolute_min_daily_rate_pct")
    if raw is None or raw == "":
        return normal
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return normal
    return value


def effective_floor(cfg: dict, age_minutes: float = 0.0,
                    floor_idle_minutes: float = 0.0) -> float:
    """当前生效的利率下限(日利率%)。

    正常下限 min_daily_rate_pct(0.026)。只有已经在该下限上挂满
    floor_hold_minutes(默认 1440 分钟 = 24 小时)后,才放开到
    absolute_min_daily_rate_pct(0.025)。绝不返回 0.0。
    """
    normal = float(cfg.get("min_daily_rate_pct", 0.0))
    absolute = absolute_min_daily_rate(cfg)
    hold = floor_hold_minutes(cfg)
    if hold > 0 and floor_idle_minutes >= hold:
        return min(normal, absolute) if absolute > 0 else normal
    return normal


def stepped_hang_rate(age_minutes: float, floor_idle_minutes: float, cfg: dict,
                      hang_start: float | None = None) -> float:
    """按时间阶梯从起始价向下走,每档恰好 rate_step_pct,间隔 rate_step_minutes。

    起始价优先用 hang_start(既有挂单出生时的 FRR 日利率%),否则用本轮 preferred
    (公开 ticker FRR×100,且不低于 min_daily_rate_pct)。例如 FRR 日利率%≈0.03335
    (年化约 12.17%),每 2 小时降 0.001:
      0.03335 → 0.03235 → 0.03135 → … → 停在 0.026(不要跳过正常下限)。
    已在 0.026 且 floor_idle_minutes ≥ 24h 后,再降一档到 0.025;绝不低于绝对下限。
    """
    preferred = preferred_hang_rate(cfg)
    normal = float(cfg.get("min_daily_rate_pct", 0.0))
    absolute = absolute_min_daily_rate(cfg)
    step = rate_step_pct(cfg)
    interval = rate_step_minutes(cfg)

    if hang_start is not None:
        start = max(float(hang_start), normal)
    elif preferred is not None:
        start = preferred
    else:
        start = normal
    if age_minutes <= 0 or interval <= 0:
        rate = start
    else:
        taken = int(age_minutes // interval)
        rate = start - taken * step

    # 夹在正常下限:下一档若会跌破 0.026,停在 0.026
    if rate < normal:
        rate = normal

    # 在正常下限挂满 24h 后,才允许再降一档到绝对下限
    if rate <= normal + 1e-12:
        hold = floor_hold_minutes(cfg)
        if hold > 0 and floor_idle_minutes >= hold:
            rate = max(absolute, normal - step)
            rate = max(rate, absolute)

    return max(rate, absolute if absolute > 0 else normal)


def destination_rate(clearing: float | None, cfg: dict, age_minutes: float = 0.0,
                     floor_idle_minutes: float = 0.0,
                     hang_start: float | None = None) -> float:
    """最终要靠拢的利率:时间阶梯挂价,不因低清算价一轮砸到下限。

    新单(年龄 0)挂在本轮牌价 FRR 日利率%(写入 preferred_daily_rate_pct)。
    清算价只用于「向上」不超过偏好的跟市;向下只走 0.001 阶梯。
    """
    scheduled = stepped_hang_rate(age_minutes, floor_idle_minutes, cfg, hang_start=hang_start)
    preferred = preferred_hang_rate(cfg)
    if clearing is not None and preferred is not None and clearing > scheduled:
        scheduled = min(clearing, preferred)
    return scheduled


def offer_target(start_rate: float, age_minutes: float, clearing: float | None,
                 cfg: dict, best_bid: float | None = None,
                 idle_minutes: float | None = None,
                 floor_idle_minutes: float | None = None,
                 current_rate: float | None = None) -> float:
    """既有挂单的目标价:从出生时的起始价按 0.001 阶梯下降,单次重挂最多降一档。

    不再因为 start_rate > best_bid 或低清算价而一轮砍到 dest/下限。
    floor_idle_minutes: 已在正常下限(0.026)上挂着的分钟数;满 24h 才允许到 0.025。
    idle_minutes 保留参数兼容旧呼叫,但不再把下限放开到 0。
    """
    floor_idle = 0.0 if floor_idle_minutes is None else float(floor_idle_minutes)
    # 既有挂单从出生起始价阶梯下降,不因本轮 FRR 波动把整条梯子抬回去
    scheduled = destination_rate(clearing, cfg, age_minutes, floor_idle, hang_start=start_rate)
    absolute = absolute_min_daily_rate(cfg)
    step = rate_step_pct(cfg)
    baseline = current_rate if current_rate is not None else start_rate
    # 单次重挂最多降 rate_step_pct;若年龄跳过了多档,下一轮再降
    if baseline is not None and step > 0 and scheduled + 1e-12 < baseline - step:
        scheduled = baseline - step
    return max(scheduled, absolute if absolute > 0 else float(cfg.get("min_daily_rate_pct", 0.0)))


def should_close_unused_loan(used: bool, rate_pct: float, floor_pct: float) -> bool:
    """只有未使用且利率低于下限的贷款才收回;已使用(credits)一律不动。"""
    if used:
        return False
    return float(rate_pct) + 1e-9 < float(floor_pct)


# ----------------------------------------------------------------------------
# 2026-12-25 策略:累计卖盘深度参考价 + FRR(封顶 0.045%)双锚起挂 + 每 40 分钟 0.0008 降价(到深度价停)
# ----------------------------------------------------------------------------
DEFAULT_ABSOLUTE_FLOOR_PCT = 0.026  # 2026-12-30 用户规则:所有挂单保底 0.026%/日
DEFAULT_UNUSED_RECALL_SPREAD_PCT = 0.002
DEFAULT_FRR_CAP_PCT = 0.045  # 起挂时 FRR 的上限(日利率%);深度价不受此上限


def absolute_floor_pct(cfg: dict) -> float:
    """绝对保底日利率%:取 min_daily_rate_pct 与 absolute_min_daily_rate_pct 中的较高者,至少不为负。"""
    vals = []
    for key in ("min_daily_rate_pct", "absolute_min_daily_rate_pct"):
        raw = cfg.get(key)
        if raw in (None, ""):
            continue
        try:
            vals.append(float(raw))
        except (TypeError, ValueError):
            continue
    return max(vals) if vals else DEFAULT_ABSOLUTE_FLOOR_PCT


def ask_depth_target(cfg: dict) -> float:
    try:
        return float(cfg.get("ask_depth_target", 0) or 0)
    except (TypeError, ValueError):
        return 0.0


def lender_ask_levels(book: list) -> list[tuple[float, float]]:
    """资金订单簿里的放贷挂单(卖盘):[(日利率%, 金额), ...]。

    Bitfinex v2 funding book 每档为 [RATE, PERIOD, COUNT, AMOUNT];
    AMOUNT > 0 为放贷方挂单(对应 ticker 的 ASK 侧),AMOUNT < 0 为借款方出价。
    所有天期都计入;RATE <= 0 或 AMOUNT <= 0 的档忽略。
    """
    out: list[tuple[float, float]] = []
    if not isinstance(book, list):
        return out
    for row in book:
        try:
            rate = float(row[0])
            amount = float(row[3])
        except (TypeError, ValueError, IndexError):
            continue
        if rate <= 0 or amount <= 0:
            continue
        out.append((rate * 100, amount))
    return out


def ask_depth_rate_from_book(book: list, target: float) -> float | None:
    """累计卖盘深度参考价(日利率%)。

    放贷卖盘按利率从低到高排序,累加金额直到累计 >= target,该档利率即参考价。
    全部卖盘累计仍不足 target 时,取最高的卖盘利率;没有卖盘或 target<=0 时 None。
    """
    asks = lender_ask_levels(book)
    if not asks or target <= 0:
        return None
    asks.sort(key=lambda x: x[0])
    cum = 0.0
    for rate, amount in asks:
        cum += amount
        if cum + 1e-9 >= target:
            return rate
    return asks[-1][0]


def frr_cap_pct(cfg: dict) -> float | None:
    """起挂时 FRR 的上限(日利率%)。缺失或无效时默认 0.045;显式 <=0 表示不封顶。"""
    raw = cfg.get("frr_cap_pct", DEFAULT_FRR_CAP_PCT)
    if raw in (None, ""):
        return DEFAULT_FRR_CAP_PCT
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_FRR_CAP_PCT
    return value if value > 0 else None


def dual_anchor_start_rate(depth_rate: float | None, frr_rate: float | None, cfg: dict) -> float:
    """新资金起挂价 = max(min(FRR, frr_cap_pct 0.045%), 累计卖盘深度价, 绝对保底)。

    FRR 封顶 0.045%/日;深度价不封顶(深度价高于 0.045% 时按深度价)。缺失的锚忽略,绝不低于保底。
    """
    floor = absolute_floor_pct(cfg)
    cands = [floor]

    def _pos(v):
        if v is None:
            return None
        try:
            fv = float(v)
        except (TypeError, ValueError):
            return None
        return fv if fv > 0 else None

    d = _pos(depth_rate)
    if d is not None:
        cands.append(d)
    f = _pos(frr_rate)
    if f is not None:
        cap = frr_cap_pct(cfg)
        cands.append(min(f, cap) if cap is not None else f)
    return max(cands)


def depth_step_target(current_rate: float, age_minutes: float, depth_rate: float | None,
                      cfg: dict) -> float:
    """既有挂单的下一步利率。

    - 当前利率低于绝对保底:抬回保底。
    - 在当前利率上挂了不到 rate_step_minutes(40 分钟):不动。
    - 满 rate_step_minutes 后无条件降到 max(当前 - step, 模式 B 下限 0.025%),不夹实时深度参考价。
    - depth_rate 参数保留以兼容既有调用,不再参与降价。
    """
    # 模式 B 降价不再夹实时深度参考价:每满 rate_step_minutes 无条件降一档,只以保底 0.026% 为底。
    floor = mode_b_floor_pct(cfg)
    cur = float(current_rate)
    if cur < floor - 1e-12:
        return floor
    if age_minutes + 1e-9 < rate_step_minutes(cfg):
        return cur
    if cur <= floor + 1e-12:
        return cur
    return max(cur - rate_step_pct(cfg), floor)


def unused_recall_spread(cfg: dict) -> float:
    raw = cfg.get("unused_recall_spread_pct", DEFAULT_UNUSED_RECALL_SPREAD_PCT)
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return DEFAULT_UNUSED_RECALL_SPREAD_PCT


def should_recall_unused_loan(used: bool, loan_rate_pct: float, depth_rate: float | None,
                              spread_pct: float = DEFAULT_UNUSED_RECALL_SPREAD_PCT) -> bool:
    """未使用贷款仅在深度参考价 >= 贷款利率 + spread 时收回;深度价缺失不收回;已使用一律不动。"""
    if used or depth_rate is None:
        return False
    return float(depth_rate) + 1e-12 >= float(loan_rate_pct) + float(spread_pct)


# ----------------------------------------------------------------------------
# 2026-12-26 策略:95% 主仓 + 5% 狙击仓;模式 A 大墙插队(升级版:0.001% 分桶,两阶段 + 真空区)
# ----------------------------------------------------------------------------
DEFAULT_WALL_UNDERCUT_PCT = 0.001
DEFAULT_SNIPER_PCT = 0.0  # 狙击仓已取消:默认 100% 主仓
DEFAULT_WALL_BUCKET_STEP_PCT = 0.001
DEFAULT_WALL_BASE_AMOUNT = 500_000.0  # 2027-01-02:USD、UST 单桶基础墙均为 50 万
DEFAULT_WALL_CONFIRM_AMOUNT = 600_000.0
DEFAULT_WALL_CUM_BASE_AMOUNT = 600_000.0  # 2027-01-02:第一阶段从最低利率累计卖盘达此金额,也作为基础墙
DEFAULT_WALL_DIRECT_FRONT_MIN_AMOUNT = 1_000_000.0  # 第一阶段基础墙 >= 此金额且 >= 保底时,直接以基础墙为目标墙
DEFAULT_WALL_VACUUM_MAX_AMOUNT = 20_000.0  # 仅作记录:真空桶 < 20,000,仍计入累计但不能作为落点
DEFAULT_WALL_VACUUM_CONSECUTIVE = 3
DEFAULT_WALL_VACUUM_TARGET_AMOUNT = 100_000.0  # 旧真空区规则已取消,不再使用
DEFAULT_WALL_TARGET_MIN_AMOUNT = 50_000.0  # 第二阶段目标墙所在桶本身金额须 >= 此值
DEFAULT_WALL_BELOW_FLOOR_FILL_AMOUNT = 1_500_000.0  # 2027-01-01 由 300 万改为 150 万;2026-12-31:低于保底的基础墙金额 > 此值时,以它为目标墙挂墙前
BELOW_FLOOR_FILL_PATH = "below_floor_fill"  # mode_a_scan path:低于保底的 > 150 万基础墙直接作为目标墙
DEFAULT_WALL_STAGE1_MAX_RATE_PCT = 0.031  # 模式 A 第一阶段基础墙上限 0.031%(含):高于此值即放弃模式 A,走模式 B
DEFAULT_WALL_STAGE2_MAX_RATE_PCT = 0.045  # 模式 A 第二阶段最高扫描利率 0.045%(含)
WALL_RATE_TOL_PCT = 1e-6  # 判断挂单是否正好在墙前时的浮点容忍(日利率%)


def _cfg_float(cfg: dict, key: str, default: float) -> float:
    raw = cfg.get(key, default)
    if raw in (None, ""):
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value


def wall_undercut_pct(cfg: dict) -> float:
    return max(0.0, _cfg_float(cfg, "wall_undercut_pct", DEFAULT_WALL_UNDERCUT_PCT))


def sniper_pct(cfg: dict) -> float:
    return max(0.0, min(1.0, _cfg_float(cfg, "sniper_pct", DEFAULT_SNIPER_PCT)))


def wall_bucket_step_pct(cfg: dict) -> float:
    step = _cfg_float(cfg, "wall_bucket_step_pct", DEFAULT_WALL_BUCKET_STEP_PCT)
    return step if step > 0 else DEFAULT_WALL_BUCKET_STEP_PCT


def wall_bucket_key(rate_pct: float, step_pct: float = DEFAULT_WALL_BUCKET_STEP_PCT) -> int:
    """日利率% 所属的分桶编号 = floor(rate_pct / step)。

    先把日利率% 四舍五入到 8 位小数,消除 0.0003 × 100 = 0.029999999999 这类二进制误差,
    再用 Decimal 做精确除法与向下取整,所以 0.030% 一定落在桶 30,0.0309% 也在桶 30,0.031% 在桶 31。
    """
    pct = round(float(rate_pct), 8)
    q = Decimal(repr(pct)) / Decimal(repr(float(step_pct)))
    return int(q.to_integral_value(rounding=ROUND_FLOOR))


def wall_bucket_rate(bucket: int, step_pct: float = DEFAULT_WALL_BUCKET_STEP_PCT) -> float:
    """分桶编号对应的日利率%(桶下沿),例如桶 35 → 0.035。"""
    return float(Decimal(int(bucket)) * Decimal(repr(float(step_pct))))


def ask_bucket_amounts(book: list, step_pct: float = DEFAULT_WALL_BUCKET_STEP_PCT) -> dict[int, float]:
    """卖盘(AMOUNT > 0,所有天期)按 0.001%/日 分桶汇总金额:{桶编号: 金额}。"""
    out: dict[int, float] = {}
    for rate, amount in lender_ask_levels(book):
        k = wall_bucket_key(rate, step_pct)
        out[k] = out.get(k, 0.0) + amount
    return out


def mode_a_scan(book: list, cfg: dict) -> dict:
    """模式 A 两阶段扫描。返回诊断字典:

    base_bucket / base_amount:第一阶段找到的最近基础墙(没有则 None)
    base_cum_amount:从最低利率累计到基础墙(含)的卖盘金额
    base_trigger:"single"(单桶达标) / "cum"(累计卖盘达标)
    start_bucket:第二阶段起点 = max(base_bucket + 1, 保底所在桶)
    target_bucket / target_rate:目标墙(没有则 None)
    path:"direct"(第一阶段巨型墙直接插队) / "normal"(厚盘累计达标) / "vacuum"(真空区后第一档 >= 真空目标) / None
    vacuum_at:触发真空区的桶(第三根连续薄桶)
    reason:文字说明
    """
    step = wall_bucket_step_pct(cfg)
    base_need = _cfg_float(cfg, "wall_base_amount", DEFAULT_WALL_BASE_AMOUNT)
    cum_need = _cfg_float(cfg, "wall_cum_base_amount", DEFAULT_WALL_CUM_BASE_AMOUNT)
    confirm_need = _cfg_float(cfg, "wall_confirm_amount", DEFAULT_WALL_CONFIRM_AMOUNT)
    vac_max = _cfg_float(cfg, "wall_vacuum_max_amount", DEFAULT_WALL_VACUUM_MAX_AMOUNT)
    vac_n = max(1, int(_cfg_float(cfg, "wall_vacuum_consecutive_buckets", DEFAULT_WALL_VACUUM_CONSECUTIVE)))
    vac_target = _cfg_float(cfg, "wall_vacuum_target_amount", DEFAULT_WALL_VACUUM_TARGET_AMOUNT)
    res = {"base_bucket": None, "base_amount": None, "base_rate": None, "start_bucket": None,
           "target_bucket": None, "target_rate": None, "path": None, "vacuum_at": None,
           "cum_at_target": None, "reason": "", "base_cum_amount": None, "base_trigger": None}
    buckets = ask_bucket_amounts(book, step) if isinstance(book, list) else {}
    if not buckets or base_need <= 0:
        res["reason"] = "无卖盘或模式 A 关闭"
        return res
    # 第一阶段:最近(利率最低)的桶,单桶合计 >= wall_base_amount,或从最低利率累计卖盘 >= wall_cum_base_amount。
    # 低于保底也只是跳过,不放弃模式 A。
    direct_need = _cfg_float(cfg, "wall_direct_front_min_amount", DEFAULT_WALL_DIRECT_FRONT_MIN_AMOUNT)
    base = None
    base_cum = 0.0
    for k in sorted(buckets):
        base_cum += buckets[k]
        if buckets[k] >= base_need - 1e-9 or (cum_need > 0 and base_cum >= cum_need - 1e-9):
            base = k
            break
    if base is None:
        res["reason"] = f"没有任何 0.001% 桶合计 >= {base_need:,.0f}"
        if cum_need > 0:
            res["reason"] += f",且累计卖盘 {base_cum:,.0f} < {cum_need:,.0f}"
            res["base_cum_amount"] = base_cum
        return res
    single_direct = direct_need > 0 and buckets[base] >= direct_need - 1e-9
    cum_trigger = cum_need > 0 and base_cum >= cum_need - 1e-9 and not single_direct
    res["base_bucket"], res["base_amount"], res["base_rate"] = base, buckets[base], wall_bucket_rate(base, step)
    res["base_cum_amount"] = base_cum
    res["base_trigger"] = "cum" if cum_trigger else "single"
    floor_bucket = wall_bucket_key(absolute_floor_pct(cfg), step)
    cap_bucket = wall_bucket_key(_cfg_float(cfg, "wall_stage2_max_rate_pct", DEFAULT_WALL_STAGE2_MAX_RATE_PCT), step)
    res["cap_bucket"] = cap_bucket
    stage1_cap_rate = _cfg_float(cfg, "wall_stage1_max_rate_pct", DEFAULT_WALL_STAGE1_MAX_RATE_PCT)
    stage1_cap_bucket = wall_bucket_key(stage1_cap_rate, step)
    res["stage1_cap_bucket"] = stage1_cap_bucket
    # 第一阶段使用独立上限(默认 0.031%):最近的基础墙 > 该上限时(无论是否 >= 1M 巨型墙或累计达标),放弃模式 A,走模式 B。
    # 第二阶段仍独立扫描到 wall_stage2_max_rate_pct(默认 0.045%,含)。
    if base > stage1_cap_bucket:
        res["reason"] = f"第一阶段基础墙 {wall_bucket_rate(base, step):.3f}% 高于 {stage1_cap_rate:.3f}% 上限,放弃模式 A"
        return res
    # 2026-12-31 用户规则:第一阶段基础墙(单个 0.001% 桶)低于保底 0.026%、但金额严格大于
    # wall_below_floor_fill_amount(150 万)时,不再跳过,直接以该基础墙为目标墙,挂到墙前
    # (墙利率 - 0.001%,P3 再多减 0.001%),墙前价可以低于 0.022% / 0.026%。
    # 金额 <= 150 万时仍按原规则跳过,从 0.026% 进入第二阶段。USD、UST 相同。
    fill_need = _cfg_float(cfg, "wall_below_floor_fill_amount", DEFAULT_WALL_BELOW_FLOOR_FILL_AMOUNT)
    if fill_need > 0 and base < floor_bucket and buckets[base] > fill_need + 1e-6:
        res.update(target_bucket=base, target_rate=wall_bucket_rate(base, step), path=BELOW_FLOOR_FILL_PATH,
                   cum_at_target=buckets[base],
                   reason=f"基础墙金额 {buckets[base]:,.0f} > {fill_need:,.0f} 且低于保底,优先挂到墙前成交")
        return res
    # 巨型墙直接插队:基础墙 >= 保底且金额 >= wall_direct_front_min_amount 时,基础墙本身就是目标墙,不进入第二阶段。
    # 基础墙低于保底时仍跳过,从保底桶进入第二阶段。
    if base >= floor_bucket and single_direct:
        res.update(target_bucket=base, target_rate=wall_bucket_rate(base, step), path="direct",
                   cum_at_target=buckets[base], reason="巨型墙直接插队")
        return res
    if base >= floor_bucket and cum_trigger:
        res.update(target_bucket=base, target_rate=wall_bucket_rate(base, step), path="direct",
                   cum_at_target=base_cum, reason=f"累计卖盘达 {cum_need:,.0f} 直接插队")
        return res
    start = max(base + 1, floor_bucket)
    res["start_bucket"] = start
    max_bucket = max(buckets)
    if max_bucket < start:
        res["reason"] = "第二阶段起点已超过订单簿最高桶"
        return res
    target_min = _cfg_float(cfg, "wall_target_min_amount", DEFAULT_WALL_TARGET_MIN_AMOUNT)
    res["cap_bucket"] = cap_bucket
    if start > cap_bucket:
        res["reason"] = "第二阶段起点已超过 0.045% 上限"
        return res
    cum = 0.0
    # 逐桶累加所有桶(含 < 20,000 的真空桶与空桶);目标墙为第一个满足 累计 >= wall_confirm_amount 或 该桶本身 >= wall_target_min_amount 的桶。
    for b in range(start, min(max_bucket, cap_bucket) + 1):
        amt = buckets.get(b, 0.0)
        cum += amt
        # 落点条件为「或」:累计 >= wall_confirm_amount,或该桶本身 >= wall_target_min_amount,任一满足即停。
        cum_ok = cum >= confirm_need - 1e-9
        bucket_ok = amt >= target_min - 1e-9
        if cum_ok or bucket_ok:
            why = ("累计达标且单桶达标" if cum_ok and bucket_ok
                   else "累计达标" if cum_ok else "单桶金额达标")
            res.update(target_bucket=b, target_rate=wall_bucket_rate(b, step), path="normal",
                       cum_at_target=cum, reason=f"第二阶段{why}")
            return res
    if max_bucket >= cap_bucket:
        res["reason"] = f"第二阶段扫到 0.045% 上限仍未找到目标墙(累计 {cum:,.0f})"
    else:
        res["reason"] = f"第二阶段扫到订单簿末尾仍未找到目标墙(累计 {cum:,.0f})"
    return res



def mode_a_target(book: list, cfg: dict) -> tuple[float, dict] | None:
    """模式 A 目标墙 (目标墙日利率%, 诊断);没有目标墙时 None(走模式 B)。"""
    res = mode_a_scan(book, cfg)
    if res["target_rate"] is None:
        return None
    return res["target_rate"], res


DEFAULT_WALL_HOLD_MAX_MINUTES = 80.0  # 模式 A 墙前挂单最长守候时间(分钟),超时作为死墙释放并直接降价
DEFAULT_WALL_RESCAN_MINUTES = 10.0  # 模式 A 每隔多少分钟按最新盘口重新对齐已有挂单


def wall_hold_max_minutes(cfg: dict) -> float:
    """模式 A 墙前挂单最长守候分钟数。缺失或无效时默认 120;<= 0 表示不设超时(一直守到墙消失)。"""
    return _cfg_float(cfg, "wall_hold_max_minutes", DEFAULT_WALL_HOLD_MAX_MINUTES)


def wall_rescan_minutes(cfg: dict) -> float:
    """模式 A 重新扫盘并对齐已有挂单的间隔(分钟)。缺失或无效时默认 10;<= 0 表示不对齐。"""
    raw = _cfg_float(cfg, "wall_rescan_minutes", DEFAULT_WALL_RESCAN_MINUTES)
    return raw


def wall_hold_timed_out(offer_age_minutes: float, cfg: dict) -> bool:
    """墙前挂单是否已守满 wall_hold_max_minutes(按交易所挂单创建时间计算的年龄)。"""
    limit = wall_hold_max_minutes(cfg)
    if limit <= 0:
        return False
    return float(offer_age_minutes) + 1e-9 >= limit


def wall_front_rate(wall_rate: float, cfg: dict, from_p3: bool = False,
                    allow_below_floor: bool = False) -> float:
    """模式 A 挂单价 = max(目标墙利率 - wall_undercut_pct, 绝对保底)。

    目标墙来自 P3 补扫时,P3 会把卖盘利率向上取整到 2 位有效数字(0.010%~0.099% 区间即 0.001% 步长),
    例如真实 0.0395% 的墙在 P3 显示为 0.040%。因此先多减一个 wall_bucket_step_pct(0.001%),
    即 max(目标墙桶 - 0.001% - 0.0001%, 保底),确保挂在真实墙的整个区间之前。
    """
    comp = wall_bucket_step_pct(cfg) if from_p3 else 0.0
    front = float(wall_rate) - comp - wall_undercut_pct(cfg)
    if allow_below_floor:
        # 低于保底的 > 150 万基础墙:墙前价不抬回 0.026% / 0.022%。
        return round(front, 8)
    return max(front, absolute_floor_pct(cfg))


def is_wall_front_offer(offer_rate: float, book: list, cfg: dict) -> bool:
    """这笔挂单是否正守在当前模式 A 目标墙前面(无状态,只看当前订单簿与挂单利率)。

    模式 A 当前能解析出目标墙,且挂单利率 ≈ max(目标墙利率 - 0.0001, 保底)(误差 <= 1e-6)时为真;
    目标墙消失或移动后不再匹配,该挂单回到模式 B。
    """
    tgt = mode_a_target(book, cfg)
    if tgt is None:
        return False
    return abs(wall_front_rate(tgt[0], cfg) - float(offer_rate)) <= WALL_RATE_TOL_PCT


def split_sniper_main(available: float, total_capital: float, non_wall_open_amount: float,
                     cfg: dict) -> tuple[float, float]:
    """有合格大墙时,把可用资金分成 (狙击仓金额→模式 B, 主仓金额→模式 A)。

    狙击仓额度 = sniper_pct × 该币种总资金(放贷中 + 挂单中 + 可用)。
    已占用 = 当前未成交且不在墙前的挂单金额(模式 B 挂单)。
    剩余额度 = max(0, 额度 - 已占用);狙击 = min(可用, 剩余额度)。
    防零头:狙击部分 < min_offer_size 时不单独挂,全部给主仓;
            主仓剩余 < min_offer_size 时并入狙击(全部走模式 B),不留挂不出去的零头。
    """
    min_size = float(cfg.get("min_offer_size", 150))
    quota = sniper_pct(cfg) * max(0.0, float(total_capital))
    remaining = max(0.0, quota - max(0.0, float(non_wall_open_amount)))
    sniper = min(float(available), remaining)
    main = float(available) - sniper
    if sniper + 1e-9 < min_size:
        return 0.0, float(available)
    if 1e-9 < main < min_size - 1e-9:
        return float(available), 0.0
    return sniper, main


DEFAULT_MODE_B_LOW_DEPTH_THRESHOLD_PCT = 0.033
DEFAULT_MODE_B_LOW_DEPTH_START_PCT = 0.033
DEFAULT_MODE_B_DEPTH_UNDERCUT_PCT = 0.001
DEFAULT_MODE_B_MIN_DAILY_RATE_PCT = 0.026  # 2026-12-30 起与全局保底一致 0.026%/日
DEFAULT_MODE_B_MAX_START_RATE_PCT = 0.05  # 模式 B 起挂价上限


def mode_b_floor_pct(cfg: dict) -> float:
    """模式 B 下限(默认 0.026%);不低于全局绝对保底 0.026%。"""
    return max(_cfg_float(cfg, "mode_b_min_daily_rate_pct", DEFAULT_MODE_B_MIN_DAILY_RATE_PCT), absolute_floor_pct(cfg))


def _depth_or_none(depth_rate):
    try:
        return None if depth_rate is None else float(depth_rate)
    except (TypeError, ValueError):
        return None


def mode_b_depth_floor(depth_rate, cfg: dict) -> float:
    """模式 B 降价时的深度下限:深度价 > 0.033% 时为 深度价 - 0.001%;深度价 <= 0.033% 时为深度价;取不到时为模式 B 下限。"""
    floor = mode_b_floor_pct(cfg)
    d = _depth_or_none(depth_rate)
    if d is None or d <= 0:
        return floor
    threshold = _cfg_float(cfg, "mode_b_low_depth_threshold_pct", DEFAULT_MODE_B_LOW_DEPTH_THRESHOLD_PCT)
    if d > threshold + 1e-12:
        d = d - max(0.0, _cfg_float(cfg, "mode_b_depth_undercut_pct", DEFAULT_MODE_B_DEPTH_UNDERCUT_PCT))
    return max(d, floor)


def mode_b_start_rate(depth_rate: float | None, cfg: dict) -> float:
    """模式 B 新资金起挂价,不再被 FRR 拉高。

    深度价 > mode_b_low_depth_threshold_pct(0.030%) 时按深度价;
    深度价 <= 0.030% 或取不到时按 mode_b_low_depth_start_pct(0.032%)。绝不低于绝对保底。
    """
    floor = mode_b_floor_pct(cfg)
    threshold = _cfg_float(cfg, "mode_b_low_depth_threshold_pct", DEFAULT_MODE_B_LOW_DEPTH_THRESHOLD_PCT)
    low_start = _cfg_float(cfg, "mode_b_low_depth_start_pct", DEFAULT_MODE_B_LOW_DEPTH_START_PCT)
    d = _depth_or_none(depth_rate)
    if d is not None and d > 0 and d > threshold + 1e-12:
        undercut = max(0.0, _cfg_float(cfg, "mode_b_depth_undercut_pct", DEFAULT_MODE_B_DEPTH_UNDERCUT_PCT))
        rate = d - undercut
        cap = _cfg_float(cfg, "mode_b_max_start_rate_pct", DEFAULT_MODE_B_MAX_START_RATE_PCT)
        if cap > 0:
            rate = min(rate, cap)
        return max(rate, floor)
    return max(low_start, floor)


def ask_cumulative_amount(book: list) -> float:
    """资金订单簿卖盘(放贷方挂单)金额合计。"""
    return sum(amount for _, amount in lender_ask_levels(book))


def dead_wall_step_target(current_rate: float, age_minutes: float, cfg: dict,
                          immediate: bool = False) -> float:
    """死墙超时后的降价:从当前挂单利率直接降,只以绝对保底 0.026% 为下限,不夹到深度参考价。

    - immediate=True(刚满 wall_hold_max_minutes 超时的那一轮):立即降一档 rate_step_pct。
    - 之后:在当前利率上挂满 rate_step_minutes 才再降一档。
    - 已在/低于绝对保底:停在保底。
    """
    floor = absolute_floor_pct(cfg)
    cur = float(current_rate)
    if cur <= floor + 1e-12:
        return floor
    if not immediate and age_minutes + 1e-9 < rate_step_minutes(cfg):
        return cur
    return max(cur - rate_step_pct(cfg), floor)


# ----------------------------------------------------------------------------
# 2026-12-30 用户规则:单笔上限 1500;所有挂单保底 0.026%/日。
# 2027-01-01 13:58 用户规则:策略利率 R >= 0.0265%/日 时,各笔挂单利率在
# [R, R+0.001%] 内随机分散(最低就是 R,不再挂 R-0.001%;最高 R+0.001%)。
# ----------------------------------------------------------------------------
LADDER_TRIGGER_RATE_PCT = 0.0265  # R >= 此值(含)才随机分散
LADDER_OFFSET_PCT = 0.001        # 分散区间宽度:最高 = R + 0.001%/日
LADDER_RATE_DECIMALS = 6         # 随机利率四舍五入到 0.000001%/日
OFFER_RATE_TOL_PCT = 1e-6


def offer_floor_pct(cfg: dict) -> float:
    """所有挂单的统一保底:全局保底与模式 B 下限取较高者(配置均为 0.026)。"""
    return max(absolute_floor_pct(cfg), mode_b_floor_pct(cfg))


def ladder_enabled_for(center_rate: float, cfg: dict) -> bool:
    return float(center_rate) + 1e-9 >= LADDER_TRIGGER_RATE_PCT


def ladder_rung_rates(center_rate: float, cfg: dict) -> list[float]:
    """中心利率 R 对应的分散区间端点(低 → 高)。

    R 先抬到保底。R < 0.0265 时只有一档 [R];R >= 0.0265 时返回 [R, R+0.001],
    表示挂单利率随机落在这个闭区间内,而不是只挂这两个端点。
    """
    floor = offer_floor_pct(cfg)
    r = round(max(float(center_rate), floor), 8)
    if not ladder_enabled_for(r, cfg):
        return [r]
    return [r, round(r + LADDER_OFFSET_PCT, 8)]


def ladder_rung_index(offer_rate: float, center_rate: float, cfg: dict) -> int | None:
    """挂单利率是否属于中心利率 R 的挂单:在分散区间 [R, R+0.001] 内(未启用分散时须等于 R)。

    属于则返回 0,否则 None。
    """
    bounds = ladder_rung_rates(center_rate, cfg)
    rate = float(offer_rate)
    if len(bounds) == 1:
        return 0 if abs(rate - bounds[0]) <= OFFER_RATE_TOL_PCT else None
    lo, hi = bounds
    if lo - OFFER_RATE_TOL_PCT <= rate <= hi + OFFER_RATE_TOL_PCT:
        return 0
    return None


def ladder_shifted_rate(offer_rate: float, old_center: float, new_center: float, cfg: dict) -> float:
    """分散区间整体平移:保持该笔相对中心 R 的随机偏移,把中心从 old_center 移到 new_center。

    平移后若新中心 < 0.0265(不再分散),落到新中心;结果不低于保底,也不超出新区间。
    """
    floor = offer_floor_pct(cfg)
    old_c = max(float(old_center), floor)
    new_c = max(float(new_center), floor)
    if ladder_rung_index(offer_rate, old_center, cfg) is None or not ladder_enabled_for(new_c, cfg):
        return round(new_c, 8)
    offset = min(max(float(offer_rate) - old_c, 0.0), LADDER_OFFSET_PCT)
    return round(max(new_c + offset, floor), 8)


def _split_cents(total_cents: int, n: int) -> list[int]:
    base, rem = divmod(total_cents, n)
    return [base + (1 if i < rem else 0) for i in range(n)]


def random_ladder_rates(n: int, low: float, high: float, rng=None) -> list[float]:
    """在 [low, high] 内随机取 n 个利率。

    n >= 2 时把区间等分成 n 段,每段内各随机取一个,再打乱顺序分配给各笔,
    这样一批挂单会分散开,而不是只落在两个端点。n == 1 时在整个区间随机取一个。
    结果四舍五入到 LADDER_RATE_DECIMALS 位小数,并夹在 [low, high] 内。
    """
    if n <= 0:
        return []
    rng = rng if rng is not None else random
    low = float(low)
    high = float(high)
    if high < low:
        high = low

    def _fix(x: float) -> float:
        return round(min(max(float(x), low), high), LADDER_RATE_DECIMALS)

    if n == 1 or high - low <= 1e-12:
        return [_fix(rng.uniform(low, high))]
    width = (high - low) / n
    rates = []
    for i in range(n):
        a = low + i * width
        b = high if i == n - 1 else low + (i + 1) * width
        rates.append(_fix(rng.uniform(a, b)))
    rng.shuffle(rates)
    return rates


def plan_ladder_offers(available: float, center_rate: float, cfg: dict,
                       rng=None) -> list[tuple[float, float]]:
    """把可用资金拆成 [(金额, 日利率%), ...]。

    - 每笔 <= max_offer_size(1500),>= min_offer_size(150);金额按分计,余下不足 0.01 的零头留在钱包。
    - R < 0.0265:单一利率 R,按 max_offer_size 均分。
    - R >= 0.0265:笔数与原先三档阶梯相同(资金够三笔各 >= 150 时至少 3 笔,只够两笔时 2 笔,
      只够一笔时 1 笔;单笔超过 1500 时再拆),各笔利率在 [R, R+0.001%] 内随机分散。
    """
    min_size = float(cfg.get("min_offer_size", 150))
    max_size = float(cfg.get("max_offer_size", 0)) or None
    if available + 1e-9 < min_size:
        return []
    total_cents = int(math.floor(available * 100 + 1e-6))
    min_cents = int(math.ceil(min_size * 100 - 1e-6))
    bounds = ladder_rung_rates(center_rate, cfg)
    if len(bounds) == 1:
        k = 1
        if max_size:
            k = max(1, math.ceil(total_cents / (max_size * 100) - 1e-9))
        k = max(1, min(k, total_cents // max(1, min_cents)))
        rate = bounds[0]
        out: list[tuple[float, float]] = []
        for c in _split_cents(total_cents, k):
            if c >= min_cents:
                out.append((c / 100, rate))
        return out

    # 沿用原先三档的笔数:先按 3 档分资金,不够三笔时减到 2 或 1,再把超过上限的档拆开。
    fit = total_cents // max(1, min_cents)
    k = 3 if fit >= 3 else (2 if fit >= 2 else 1)
    shares = _split_cents(total_cents, k)
    amounts: list[float] = []
    for cents in shares:
        if max_size:
            n = max(1, math.ceil(cents / (max_size * 100) - 1e-9))
        else:
            n = 1
        n = max(1, min(n, cents // max(1, min_cents)))
        for c in _split_cents(cents, n):
            if c >= min_cents:
                amounts.append(c / 100)
    rates = random_ladder_rates(len(amounts), bounds[0], bounds[1], rng=rng)
    return list(zip(amounts, rates))


# ----------------------------------------------------------------------------
# 2026-12-30 用户规则:两段式保底。
# 正常保底 min_daily_rate_pct(0.026%)。挂单在 0.026% 上挂满 floor_hold_minutes(180 分钟)
# 仍未成交,降 floor_step_pct(0.001%) 到 0.025%;之后低于 0.026% 的挂单在当前利率上
# 每挂满 floor_step_minutes(60 分钟)再降 0.001%,最低到 absolute_min_daily_rate_pct(0.022%)。
# 注意 absolute_floor_pct() 取 min 与 absolute 的较高者,仍是正常保底 0.026%,不受影响。
# ----------------------------------------------------------------------------
DEFAULT_FLOOR_STEP_PCT = 0.001
DEFAULT_FLOOR_STEP_MINUTES = 60.0


def hard_floor_pct(cfg: dict) -> float:
    """两段式保底的绝对下限(默认 absolute_min_daily_rate_pct);不高于正常保底。"""
    normal = float(cfg.get("min_daily_rate_pct", 0.0) or 0.0)
    value = absolute_min_daily_rate(cfg)
    if value <= 0:
        return normal
    return min(value, normal) if normal > 0 else value


def floor_step_pct(cfg: dict) -> float:
    return _cfg_float(cfg, "floor_step_pct", DEFAULT_FLOOR_STEP_PCT) or DEFAULT_FLOOR_STEP_PCT


def floor_step_minutes(cfg: dict) -> float:
    v = _cfg_float(cfg, "floor_step_minutes", DEFAULT_FLOOR_STEP_MINUTES)
    return v if v > 0 else DEFAULT_FLOOR_STEP_MINUTES


def floor_break_enabled(cfg: dict) -> bool:
    """floor_hold_minutes > 0 且绝对下限低于正常保底时启用两段式保底。"""
    normal = float(cfg.get("min_daily_rate_pct", 0.0) or 0.0)
    return floor_hold_minutes(cfg) > 0 and hard_floor_pct(cfg) < normal - 1e-12


def floor_break_next_rate(current_rate: float, age_minutes: float, cfg: dict) -> float | None:
    """两段式保底的下一步利率;本轮不该降时返回 None。

    age_minutes 是挂单在「当前利率」上挂了多久(交易所创建时间起算,撤单重挂后重新计时)。
    - 当前利率 ≈ 正常保底 0.026%:挂满 floor_hold_minutes 后降一档。
    - 绝对下限 <= 当前利率 < 0.026%:挂满 floor_step_minutes 后降一档。
    - 已在绝对下限或更高利率:None。
    """
    if not floor_break_enabled(cfg):
        return None
    normal = float(cfg.get("min_daily_rate_pct", 0.0))
    hard = hard_floor_pct(cfg)
    cur = float(current_rate)
    if cur > normal + 1e-9 or cur <= hard + 1e-9:
        return None
    if cur >= normal - 1e-9:
        if age_minutes + 1e-9 < floor_hold_minutes(cfg):
            return None
    elif age_minutes + 1e-9 < floor_step_minutes(cfg):
        return None
    nxt = round(max(cur - floor_step_pct(cfg), hard), 8)
    return nxt if nxt < cur - 1e-12 else None
