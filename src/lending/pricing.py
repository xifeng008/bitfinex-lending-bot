#!/usr/bin/env python3
"""挂单定价纯函数(无网络 I/O)。

供 bot.py 编排、backtest.py 回测、test_bot.py 单元测试共用。
"""
from __future__ import annotations

import math

from lending.bfx import MAX_PERIOD_DAYS, MIN_PERIOD_DAYS, PT_AMOUNT, PT_MTS, PT_PERIOD, PT_RATE

def clamp_period(days) -> int:
    """天期硬性限制在 [MIN_PERIOD_DAYS, MAX_PERIOD_DAYS],config 设错也不会锁仓超过一周。"""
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

    先用「资金 ÷ 最小额」决定笔数再等分,天然不会产生低于最小额的零头单;
    金额一律无条件舍去到 0.01,总和才不会因浮点尾差超过余额被交易所拒单。
    """
    min_size = float(cfg.get("min_offer_size", 150))
    max_size = float(cfg.get("max_offer_size", 0)) or None
    steps = max(1, int(cfg.get("num_ladder_steps", 4)))
    if available < min_size:
        return []
    n = min(steps, int(available // min_size))
    if max_size:
        n = max(n, math.ceil(available / max_size))
    n = max(1, min(n, int(available // min_size)))
    chunk = math.floor(available / n * 100) / 100
    return [chunk] * n if chunk >= min_size else []


def pick_period(rate_pct: float, market: int, spike_rate_pct: float, cfg: dict) -> int:
    """天期:7 天期市场成交的就是 7 天;2 天期市场的单,只有利率高到「近一周尖峰」才锁满上限。"""
    max_days = clamp_period(cfg.get("max_period_days", MAX_PERIOD_DAYS))
    if market >= MAX_PERIOD_DAYS:
        return min(max_days, clamp_period(market))
    if spike_rate_pct > 0 and rate_pct >= spike_rate_pct:
        return max_days
    return MIN_PERIOD_DAYS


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
    if (clearing_by_market is not None and MAX_PERIOD_DAYS in clearing_by_market
            and float(cfg.get("switch_to_short_after_minutes", 45)) <= 0
            and float(cfg.get("fast_fill_share", 0)) <= 0):
        dest = destination_rate(clearing_by_market.get(MAX_PERIOD_DAYS), cfg)
        active[MAX_PERIOD_DAYS] = active.get(MAX_PERIOD_DAYS) or [dest]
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
        if (clearing_by_market is not None and MAX_PERIOD_DAYS in clearing_by_market
                and float(cfg.get("switch_to_short_after_minutes", 45)) <= 0
                and share <= 0 and MAX_PERIOD_DAYS in active):
            market = MAX_PERIOD_DAYS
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
      - cached: 成交暂时取不到,沿用进程内上一份;本轮不重挂既有挂单
      - none: 既无新资料也无缓存;本轮不重挂、也不依行情挂新单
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
    """用户选定的偏好挂单价(日利率%)。<=0 或未设表示不封顶、不作为默认挂价。"""
    raw = cfg.get("preferred_daily_rate_pct")
    if raw is None or raw == "":
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return value


DEFAULT_FLOOR_HOLD_MINUTES = 1440.0  # 24 小时


def floor_hold_minutes(cfg: dict) -> float:
    """挂单至少要挂满多少分钟才允许低于 min_daily_rate_pct。<=0 表示永不放宽。"""
    raw = cfg.get("floor_hold_minutes", DEFAULT_FLOOR_HOLD_MINUTES)
    if raw is None or raw == "":
        return DEFAULT_FLOOR_HOLD_MINUTES
    try:
        return float(raw)
    except (TypeError, ValueError):
        return DEFAULT_FLOOR_HOLD_MINUTES


def floor_relaxed(age_minutes: float, cfg: dict) -> bool:
    hold = floor_hold_minutes(cfg)
    return hold > 0 and age_minutes >= hold


def effective_floor(cfg: dict, age_minutes: float = 0.0) -> float:
    """当前生效的利率下限(日利率%)。

    用户规则:年化最低约 9%(min_daily_rate_pct=0.0247%/日),除非挂单满
    floor_hold_minutes(默认 1440 分钟 = 24 小时)仍无人买入,才允许低于该下限
    跟随现时 bid/清算价抢成交。新资金(年龄 0)永远受下限约束。
    """
    if floor_relaxed(age_minutes, cfg):
        return 0.0
    return float(cfg.get("min_daily_rate_pct", 0.0))


def destination_rate(clearing: float | None, cfg: dict, age_minutes: float = 0.0) -> float:
    """最终要靠拢的利率:清算价先封在 preferred_daily_rate_pct,再与下限取高。

    用户偏好挂价(当前 0.035)是「起始/上限」,不会为了追 7 天期最高 bid
    或 1h 高点而挂得更高;若现时最佳 bid 更低,则跟 bid,以免挂在簿上方。
    从未低于 min_daily_rate_pct。
    """
    floor = effective_floor(cfg, age_minutes)
    preferred = preferred_hang_rate(cfg)
    if clearing is None:
        return max(floor, preferred) if preferred is not None else floor
    rate = clearing
    if preferred is not None:
        rate = min(rate, preferred)
    return max(floor, rate)


def offer_target(start_rate: float, age_minutes: float, clearing: float | None,
                 cfg: dict, best_bid: float | None = None,
                 idle_minutes: float | None = None) -> float:
    """既有挂单的目标价:向上立刻跟上;高于偏好挂价或现时最佳 bid 则立刻降到目标。

    已按偏好价(如 0.035)挂出、市场走弱时,才按 decay_minutes 线性降到下限,
    不会一轮砍到下限以下。
    """
    # 24 小时下限例外看「资金挂着等人借」的时长 idle_minutes(跨重挂保留),
    # 不看衰减用的 age_minutes(进程重启会归零)。未传时退回 age_minutes。
    floor_age = age_minutes if idle_minutes is None else max(age_minutes, idle_minutes)
    dest = destination_rate(clearing, cfg, floor_age)
    if start_rate <= dest:
        return dest
    preferred = preferred_hang_rate(cfg)
    # 高于用户偏好挂价(0.0367 vs 0.035)或挂在最佳 bid 上方:下一轮立刻降到 dest
    if preferred is not None and start_rate > preferred + 1e-12:
        return dest
    if best_bid is not None and start_rate > best_bid + 1e-12:
        return dest
    # 挂满 floor_hold_minutes 仍没人借:下限已放宽,直接降到 dest(可低于 min_daily_rate_pct),
    # 不再受衰减计时影响(衰减计时在进程重启后会归零)。
    if floor_relaxed(floor_age, cfg):
        return dest
    decay = float(cfg.get("decay_minutes", 90))
    if decay <= 0 or age_minutes <= 0:
        return max(start_rate, dest)
    frac = min(1.0, age_minutes / decay)
    return start_rate - (start_rate - dest) * frac

def should_close_unused_loan(used: bool, rate_pct: float, floor_pct: float) -> bool:
    """只有未使用且利率低于下限的贷款才收回;已使用(credits)一律不动。"""
    if used:
        return False
    return float(rate_pct) + 1e-9 < float(floor_pct)

