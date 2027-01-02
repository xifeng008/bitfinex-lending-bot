#!/usr/bin/env python3
"""Bitfinex 绿叶放贷自动挂单机器人。

每一轮(单次或在 LOOP_MINUTES 内每隔 LOOP_INTERVAL_SECONDS 重复):
  1. 读取 config.json 与 API 金钥(环境变量 BFX_API_KEY / BFX_API_SECRET)
  2. 对每个启用的币别:
     a. 抓全市场最近几小时的实际成交,整理出设定天期(默认 30 天)的成交利率分布
     b. 已挂未成交的单:依「挂了多久」把目标价从高分位往低分位递减,偏高就撤单重挂
     c. 读取 funding 钱包可用余额;零头不足最小挂单额时,撤回最新一笔挂单并入
     d. 新资金拆成多笔,默认挑目标价较高的市场;长天期闲置过久则改挂短天期
  3. 任一币别失败以非零状态码结束,让 GitHub Actions 显示红灯

挂单天期硬性上限 MAX_PERIOD_DAYS(120 天),config 设更大也会被压回来。

2026-12-26 策略:95% 主仓 + 5% 狙击仓。主仓按 0.001% 分桶做两阶段大墙扫描:先找最近的基础墙(2027-01-02 起 USD、UST 单桶均为 50 万,或累计 60 万),再向上累计
(UST 50 万 / USD 100 万)或经真空区找目标墙;找到时走模式 A,挂 目标墙利率 - 0.0001%,目标墙前价不变就不降价,
否则回到模式 B;狙击仓始终走模式 B。
模式 B:新资金起挂 max(min(FRR, 0.045%), 累计卖盘深度价, 0.020%);既有挂单每 40 分钟
在仍高于深度价时降 0.0008%/日,降到深度价停住排队,绝不低于 0.020%/日。
设 DRY_RUN=1 只会印出将执行的动作,不会真的下单/取消。
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from lending.bfx import (
    API_BASE,
    C_AMOUNT,
    C_ID,
    C_PERIOD,
    C_RATE,
    C_RENEW,
    MAX_PERIOD_DAYS,
    REFERENCE_PERIOD_DAYS,
    MIN_PERIOD_DAYS,
    O_AMOUNT,
    O_ID,
    O_MTS_CREATED,
    O_PERIOD,
    O_RATE,
    SCRIPT_DIR,
    TRADES_LIMIT,
    W_AVAILABLE,
    W_BALANCE,
    W_CURRENCY,
    W_TYPE,
    Bitfinex,
    load_dotenv,
    log,
)
from lending.pages_sync import (
    book_fingerprint,
    latest_local_run,
    trigger_pages_dashboard,
)
from lending.pricing import (
    _BANDS_CACHE,
    choose_pricing_bands,
    clamp_period,
    best_lend_bid,
    clearing_rate,
    ask_depth_rate_from_book,
    lender_ask_levels,
    ask_depth_target,
    depth_step_target,
    dead_wall_step_target,
    floor_break_enabled,
    floor_break_next_rate,
    hard_floor_pct,
    ladder_rung_index,
    ladder_rung_rates,
    ladder_shifted_rate,
    offer_floor_pct,
    plan_ladder_offers,
    rate_step_minutes,
    rate_step_pct,
    dual_anchor_start_rate,
    mode_b_start_rate,
    ask_cumulative_amount,
    is_wall_front_offer,
    mode_a_scan,
    BELOW_FLOOR_FILL_PATH,
    sniper_pct,
    split_sniper_main,
    wall_bucket_step_pct,
    wall_front_rate,
    wall_hold_max_minutes,
    wall_hold_timed_out,
    wall_rescan_minutes,
    should_recall_unused_loan,
    unused_recall_spread,
    destination_rate,
    group_rates,
    offer_target,
    parse_funding_book,
    percentile,
    period_fills,
    pick_period,
    plan_new_offers,
    remember_bands,
    short_market,
    restore_long_market,
    should_close_unused_loan,
    should_switch_to_short,
    split_amount,
    target_rate,
)

# 挂单「出生时间」与定价市场。撤单重挂会换新 ID,靠这张表让新单继承旧单的年龄,
# 递减定价才不会每次重挂都从最高分位重来。只存在内存里,长跑模式下跨轮有效。
OFFER_BORN: dict[int, float] = {}
OFFER_MARKET: dict[int, int] = {}
# 挂单开始衰减时的利率。撤单重挂要继承,向下才不会一轮砍到底。
OFFER_START_RATE: dict[int, float] = {}
# 资金「开始挂着等人借」的时间(epoch ms)。撤单重挂可继承;向上重挂时重置。
OFFER_IDLE_SINCE: dict[int, float] = {}
# 挂单第一次到达正常下限(min_daily_rate_pct, 0.026)的时间(epoch ms)。
# 24 小时从「到达 0.026」起算,不是从首次挂出起算;满 24h 才允许再降到 0.025。
# 进程重启后:用交易所 O_MTS_CREATED 播种 born / at_floor_since,2h 降价与 24h 下限计时才能跨长跑续上。
OFFER_AT_FLOOR_SINCE: dict[int, float] = {}
# 每个币别上次「零头并单」的时间戳(epoch 秒)。每分钟为 0.01 撤单重挂会丢掉簿上排队位置,
# 还会清掉 OFFER_BORN 让新单从 start_percentile 重来。
LAST_DUST_AT: dict[str, float] = {}
# 每个币别最近一次「超时释放」的模式 A 墙前价(死墙)。进程内记忆;长跑重启后清空,
# 最坏情况是重启后把已降价的单重新对齐回同一死墙一次,之后再次超时释放。
DEAD_WALL_FRONT: dict[str, float] = {}
# 交易所拒绝收回的未使用贷款 ID → 下次可再试的时间(epoch 秒)
CLOSE_FAIL_UNTIL: dict[int, float] = {}
CLOSE_RETRY_SECONDS = 6 * 3600
# 2026-12-30 新规则上线后,每个币种在本进程内第一次运行时,把已有未成交挂单全部撤掉,
# 由后面的新资金逻辑按新规则(单笔 <= 1500、保底 0.026%、阶梯)重挂。只做一次;
# 只撤未成交挂单(auth/w/funding/offer/cancel),不碰已撮合的 loans / credits。
LADDER_MIGRATED: set[str] = set()
# 阶梯挂单所属的中心利率 R(内存;进程重启后丢失,届时按当前目标价推断)。
OFFER_CENTER: dict[int, float] = {}
DEFAULT_DUST_INTERVAL_MINUTES = 45
# 可用余额低于此值不触发零头并单(默认 5 UST)。Bitfinex 金额向下取整到 0.01 后,
# 钱包常残留 0.00x,若门槛为 0 会每 45 分钟撤最新挂单并用 FRR 重挂,把降价进度打回原形。
DEFAULT_MIN_DUST_CONSOLIDATE_SIZE = 5.0


def load_pricing_market(client: Bitfinex, symbol: str, cfg: dict
                       ) -> tuple[dict[int, list[float]] | None, dict, list, list]:
    """取最近 band_hours 小时成交,以及最长天期订单簿(放贷 bid + 借款 ask)。

    成交取不到时回传 (None, {}, [], []),由呼叫端沿用缓存;既有挂单仍按时间阶梯降价,
    绝不用订单簿单独把挂单砸到廉价档。订单簿只在成交成功时用来把清算价
    封顶在现时最佳放贷 bid,避免挂在簿上方没人买。
    """
    hours = float(cfg.get("band_hours", 4))
    periods = tuple(sorted({clamp_period(p) for p in cfg.get("markets", [2, 7])}))
    now_ms = time.time() * 1000
    start = int(now_ms - hours * 3_600_000)
    try:
        trades = client.public(f"trades/{symbol}/hist?limit={TRADES_LIMIT}&start={start}&sort=-1")
    except Exception as exc:  # noqa: BLE001 — 公开行情失败不该中断放贷,也不该砸到订单簿
        log(f"{symbol}: 取成交纪录失败,本轮不改用订单簿 — {exc}")
        return None, {}, [], []
    if not isinstance(trades, list):
        log(f"{symbol}: 成交纪录格式异常({type(trades).__name__}),本轮不改用订单簿")
        return None, {}, [], []
    bands = group_rates(trades, periods)
    fills = period_fills(trades, periods, now_ms=now_ms, window_ms=hours * 3_600_000)
    if not any(bands.values()) and not any(fills.values()):
        log(f"{symbol}: 近 {hours:g} 小时无可用成交,本轮不改用订单簿")
        return None, {}, [], []
    book_bids: list = []
    book_asks: list = []
    try:
        raw = client.public(f"book/{symbol}/P2?len=100")
        book_bids, book_asks = parse_funding_book(raw, REFERENCE_PERIOD_DAYS)
    except Exception as exc:  # noqa: BLE001 — 没有簿就只用成交清算
        log(f"{symbol}: 取订单簿失败,只用成交清算价 — {exc}")
    return bands, fills, book_asks, book_bids


def market_bands(client: Bitfinex, symbol: str, cfg: dict) -> dict[int, list[float]] | None:
    """兼容旧接口:只回传成交带。"""
    bands, *_ = load_pricing_market(client, symbol, cfg)
    return bands


_SPIKE_CACHE: dict[str, tuple[float, float]] = {}


def spike_rate(client: Bitfinex, symbol: str, cfg: dict) -> float:
    """「近一周尖峰」门槛:过去 spike_lookback_hours 小时 2 天期每小时收盘价的第 spike_percentile 分位。

    2 天期挂单的利率一旦到这个水位,就把天期拉到上限锁住 ——
    回测显示尖峰过后 30 天的平均利率只有尖峰时的一半,早锁早赚。每 15 分钟更新一次即可。
    """
    q = float(cfg.get("spike_percentile", 90))
    if q >= 100:
        return 0.0
    cached = _SPIKE_CACHE.get(symbol)
    if cached and time.time() - cached[0] < 900:
        return cached[1]
    hours = int(cfg.get("spike_lookback_hours", 168))
    try:
        candles = client.public(f"candles/trade:1h:{symbol}:p2/hist?limit={min(hours, 10000)}")
        closes = sorted(float(c[2]) * 100 for c in candles if c[5])
        thr = percentile(closes, q) if closes else 0.0
    except Exception as exc:  # noqa: BLE001 — 拿不到就不锁仓
        log(f"{symbol}: 取 K 线失败,本轮不启用尖峰锁仓 — {exc}")
        thr = 0.0
    _SPIKE_CACHE[symbol] = (time.time(), thr)
    return thr


def funding_frr_daily_pct(client: Bitfinex, symbol: str) -> float | None:
    """公开 ticker 的 FRR → 日利率%。

    GET /v2/ticker/{symbol} 第一项是 FRR(小数日利率),日利率% = FRR × 100。
    例: fUST FRR=0.0003335 → 0.03335%/日 → 年化约 12.17%。失败回 None。
    """
    try:
        tick = client.public(f"ticker/{symbol}")
        frr = abs(float(tick[0]))
    except Exception as exc:  # noqa: BLE001 — ticker 失败时退回 config 偏好/下限
        log(f"{symbol}: 取 FRR ticker 失败 — {exc}")
        return None
    if frr <= 0:
        return None
    return frr * 100


def deployed_amount(client: Bitfinex, symbol: str) -> float:
    """已投入放贷的总额:生息中的部位 + 还挂在市场上未成交的单。"""
    total = 0.0
    for kind in ("credits", "loans"):
        for pos in client.auth(f"auth/r/funding/{kind}/{symbol}"):
            total += abs(float(pos[C_AMOUNT] or 0))
    for offer in client.auth(f"auth/r/funding/offers/{symbol}"):
        total += abs(float(offer[O_AMOUNT] or 0))
    return total


def funding_available(client: Bitfinex, currency: str) -> float:
    for w in client.auth("auth/r/wallets"):
        if w[W_TYPE] == "funding" and w[W_CURRENCY] == currency:
            if w[W_AVAILABLE] is None:
                raise RuntimeError(f"{currency} funding 钱包没有回传可用余额")
            return float(w[W_AVAILABLE])
    return 0.0



def dust_interval_seconds(cfg: dict) -> float:
    """零头并单最短间隔(秒)。config 的 consolidate_dust_minutes,默认 45 分钟。"""
    minutes = float(cfg.get("consolidate_dust_minutes", DEFAULT_DUST_INTERVAL_MINUTES))
    return max(0.0, minutes) * 60.0


def min_dust_consolidate_size(cfg: dict) -> float:
    """触发零头并单的最小可用余额。默认 5;更小的取整残留永不撤单重挂。"""
    return float(cfg.get("min_dust_consolidate_size", DEFAULT_MIN_DUST_CONSOLIDATE_SIZE))


def format_dust_amount(available: float) -> str:
    """日志里的零头金额:小于 0.01 时多给两位,避免印成 0.00。"""
    if 0 < abs(available) < 0.01:
        return f"{available:.4f}"
    return f"{available:.2f}"


def should_consolidate_dust(available: float, min_size: float, has_live: bool,
                            enabled: bool, last_ts: float, now: float,
                            interval_sec: float,
                            min_dust: float = DEFAULT_MIN_DUST_CONSOLIDATE_SIZE) -> bool:
    """是否该为「可用余额不足最小挂单额」撤一笔挂单并入。

    只有 available >= min_dust(默认 5)且 < min_size 才考虑;更小的取整残留(如 0.0023)
    永不触发。interval_sec<=0 时不限频(旧行为);否则必须已经有过计时起点(last_ts>0)
    且满间隔才撤单。进程刚启动时先由呼叫端写入 LAST_DUST_AT,避免一开机就撤单丢排队。
    """
    if not enabled or not has_live:
        return False
    if not (min_dust <= available < min_size):
        return False
    if interval_sec <= 0:
        return True
    if last_ts <= 0:
        return False
    return (now - last_ts) >= interval_sec


# ----------------------------------------------------------------------------
# 下单
# ----------------------------------------------------------------------------

def idle_since_ms(offer: list, oid: int, now_ms: float) -> float:
    """这笔挂单背后的资金从什么时候开始挂着等人借(epoch ms)。

    取内存里继承的 OFFER_IDLE_SINCE 与交易所挂单建立时间 O_MTS_CREATED 中较早者。
    """
    cands = []
    for v in (offer[O_MTS_CREATED], OFFER_IDLE_SINCE.get(oid)):
        try:
            fv = float(v) if v is not None else 0.0
        except (TypeError, ValueError):
            fv = 0.0
        if fv > 0:
            cands.append(fv)
    return min(min(cands), now_ms) if cands else now_ms


def offer_created_ms(offer: list, now_ms: float) -> float:
    """交易所挂单建立时间(epoch ms)。缺失、非正或明显在未来时退回 now_ms。"""
    try:
        created = float(offer[O_MTS_CREATED] or 0)
    except (TypeError, ValueError, IndexError):
        created = 0.0
    # 允许最多 60 秒的时钟偏差;更大的「未来」时间视为坏数据
    if created <= 0 or created > now_ms + 60_000:
        return now_ms
    return created


def parse_submit_offer_id(resp) -> int | None:
    """从 Bitfinex auth/w/funding/offer/submit 回包解析新挂单 ID。

    实盘常见形状:resp[4] 就是 offer 数组,元素 0 是整数 ID。
    偶发嵌套:resp[4][0] 才是 offer 数组。两种都要能解析,否则 OFFER_BORN 写不进去,
    每轮重挂都会把降价计时清零。
    """
    try:
        payload = resp[4]
    except (TypeError, IndexError, KeyError):
        return None
    if not isinstance(payload, (list, tuple)) or not payload:
        return None
    try:
        head = payload[0]
        if isinstance(head, (list, tuple)):
            return int(head[O_ID])
        return int(payload[O_ID])
    except (TypeError, IndexError, ValueError):
        return None


def submit_offer(client: Bitfinex, symbol: str, amount: float, rate_pct: float, period: int,
                 dry_run: bool, born_ms: float | None = None, market: int = 0,
                 start_rate: float | None = None, idle_ms: float | None = None,
                 floor_ms: float | None = None) -> int | None:
    period = clamp_period(period)  # 最后一道防线:绝不送出超过 MAX_PERIOD_DAYS 的挂单
    rate = rate_pct / 100  # API 用小数日利率
    if dry_run:
        return None
    resp = client.auth("auth/w/funding/offer/submit", {
        "type": "LIMIT",
        "symbol": symbol,
        "amount": f"{amount:.6f}",
        "rate": f"{rate:.9f}",
        "period": period,
    })
    status, text = resp[6], resp[7]
    if status != "SUCCESS":
        raise RuntimeError(f"挂单失败: {status} — {text}")
    new_id = parse_submit_offer_id(resp)
    if new_id is not None:
        OFFER_BORN[new_id] = born_ms if born_ms is not None else time.time() * 1000
        if market:
            OFFER_MARKET[new_id] = market
        OFFER_START_RATE[new_id] = start_rate if start_rate is not None else rate_pct
        OFFER_IDLE_SINCE[new_id] = idle_ms if idle_ms is not None else time.time() * 1000
        if floor_ms is not None:
            OFFER_AT_FLOOR_SINCE[new_id] = floor_ms
        elif new_id in OFFER_AT_FLOOR_SINCE:
            OFFER_AT_FLOOR_SINCE.pop(new_id, None)
    time.sleep(0.5)  # 避开 rate limit
    return new_id



BOOK_LEN = 250  # P2 每侧最多 250 档;用 250 以免大墙落在 100 档之外


def fetch_funding_book(client: Bitfinex, symbol: str, precision: str = "P2") -> list | None:
    """公开资金订单簿原始档位(默认 P2,精度 0.0001%;模式 A 补扫时传 P3)。取不到或格式异常时 None。"""
    try:
        raw = client.public(f"book/{symbol}/{precision}?len={BOOK_LEN}")
    except Exception as exc:  # noqa: BLE001 — 深度取不到时起挂退回 FRR/保底,降价按时间走
        log(f"{symbol}: 取资金订单簿失败,本轮无深度参考价、不识别大墙 — {exc}")
        return None
    if not isinstance(raw, list):
        log(f"{symbol}: 资金订单簿格式异常({type(raw).__name__}),本轮无深度参考价、不识别大墙")
        return None
    return raw


def fetch_ask_depth_rate(client: Bitfinex, symbol: str, cfg: dict) -> float | None:
    """公开资金订单簿 P2(精度 0.0001%) 的累计卖盘深度参考价(日利率%)。取不到时 None。"""
    target = ask_depth_target(cfg)
    if target <= 0:
        return None
    raw = fetch_funding_book(client, symbol)
    if raw is None:
        return None
    return ask_depth_rate_from_book(raw, target)


def currency_total_capital(client: Bitfinex, symbol: str, offers_snapshot: list,
                           available: float) -> float:
    """该币种总资金 = 放贷中(credits + loans) + 当前挂单中 + 可用。

    挂单中按交易所当前挂单重新读取(本轮降价重挂/并单之后);读取失败时退回本轮开始时的挂单快照。
    """
    total = max(0.0, float(available))
    try:
        for kind in ("credits", "loans"):
            for pos in client.auth(f"auth/r/funding/{kind}/{symbol}"):
                total += abs(float(pos[C_AMOUNT] or 0))
    except Exception as exc:  # noqa: BLE001
        log(f"{symbol}: 读取放贷仓位失败,狙击仓额度只按挂单与可用估算 — {exc}")
    live = offers_snapshot
    try:
        got = client.auth(f"auth/r/funding/offers/{symbol}")
        if isinstance(got, list):
            live = got
    except Exception:  # noqa: BLE001
        pass
    for o in live or []:
        try:
            total += abs(float(o[O_AMOUNT] or 0))
        except (TypeError, ValueError, IndexError):
            continue
    return total


def live_offers_or_snapshot(client: Bitfinex, symbol: str, offers: list, repriced: set,
                            dry_run: bool) -> list:
    """本轮调整之后仍在簿上的挂单。dry_run 时用开始时快照去掉已撤单的。"""
    if dry_run:
        return [o for o in offers if int(o[O_ID]) not in repriced]
    try:
        live = client.auth(f"auth/r/funding/offers/{symbol}")
        return live if isinstance(live, list) else []
    except Exception:  # noqa: BLE001
        return [o for o in offers if int(o[O_ID]) not in repriced]


def amount_s(offer: list) -> str:
    try:
        return f"{abs(float(offer[O_AMOUNT])):.2f}"
    except (TypeError, ValueError, IndexError):
        return "?"


def close_unused_loans_below_floor(client: Bitfinex, symbol: str, currency: str,
                                   cfg: dict, dry_run: bool,
                                   depth_rate: float | None = None) -> int:
    """收回「市价明显高于自身利率」的未使用贷款,资金回到钱包后本轮重挂。

    条件:深度参考价可用,且 深度参考价 >= 贷款利率 + unused_recall_spread_pct(0.002)。
    不再因为贷款利率低于 min_daily_rate_pct 就收回。
    只打 auth/r/funding/loans(未使用);不会去动 credits(已使用)。
    """
    # 用户要求(2026-12-25):关闭未使用贷款收回。默认 false,只有显式 recall_unused_loans=true 才会收回。
    if not bool(cfg.get("recall_unused_loans", False)):
        return 0
    spread = unused_recall_spread(cfg)
    try:
        loans = client.auth(f"auth/r/funding/loans/{symbol}")
    except Exception as exc:  # noqa: BLE001
        log(f"{currency}: 读取未使用贷款失败,本轮不收回 — {exc}")
        return 0
    if not isinstance(loans, list):
        log(f"{currency}: 未使用贷款回传格式异常({type(loans).__name__}),本轮不收回")
        return 0
    to_close = []
    for loan in loans:
        if not isinstance(loan, list):
            continue
        try:
            oid = int(loan[C_ID])
            rate_pct = float(loan[C_RATE] or 0) * 100
            amount = abs(float(loan[C_AMOUNT] or 0))
            period = int(loan[C_PERIOD] or 0)
            side = int(loan[2]) if len(loan) > 2 and loan[2] is not None else 1
        except (TypeError, ValueError, IndexError):
            continue
        # side: 1=放贷方, 0=同时是借贷方; -1=借款方(不该动)
        if side < 0:
            continue
        if should_recall_unused_loan(used=False, loan_rate_pct=rate_pct,
                                     depth_rate=depth_rate, spread_pct=spread):
            to_close.append((oid, rate_pct, amount, period))
    now = time.time()
    pending = [(oid, r, a, p) for oid, r, a, p in to_close if now >= CLOSE_FAIL_UNTIL.get(oid, 0)]
    skipped = len(to_close) - len(pending)
    depth_s = "无" if depth_rate is None else f"{depth_rate:.4f}%/日"
    log(f"{currency}: 未使用贷款 {len(loans)} 笔,深度参考价 {depth_s},"
        f"其中 {len(to_close)} 笔满足 深度价 >= 贷款利率 + {spread:.4f}%"
        + (f",{skipped} 笔近期已拒收回、暂不重试" if skipped else ",将收回后重挂"))
    closed = 0
    for oid, rate_pct, amount, period in pending:
        log(f"{currency}: 收回未使用贷款 #{oid} — {amount:.2f} @ {rate_pct:.4f}%/日,{period} 天"
            f"(深度参考价 {depth_s} >= 贷款利率 + {spread:.4f}%)")
        if not dry_run:
            try:
                resp = client.auth("auth/w/funding/close", {"id": oid})
                status = resp[6] if isinstance(resp, list) and len(resp) > 6 else None
                text = resp[7] if isinstance(resp, list) and len(resp) > 7 else resp
                if status != "SUCCESS":
                    log(f"{currency}: 收回未使用贷款 #{oid} 失败 — {status}: {text}")
                    CLOSE_FAIL_UNTIL[oid] = now + CLOSE_RETRY_SECONDS
                    continue
                time.sleep(1)
            except Exception as exc:  # noqa: BLE001 — 单笔失败不阻断其余
                log(f"{currency}: 收回未使用贷款 #{oid} 失败 — {exc}")
                msg = str(exc)
                # 放贷方通常不能提前撤回已成交未使用贷款;避免每分钟打 10 次 500
                if "could not be closed" in msg.lower() or "10001" in msg:
                    CLOSE_FAIL_UNTIL[oid] = now + CLOSE_RETRY_SECONDS
                continue
        closed += 1
        CLOSE_FAIL_UNTIL.pop(oid, None)
    return closed


def _below_floor_ladder_cfg(cfg: dict, center: float) -> dict:
    # 低于保底的 > 150 万基础墙前价:给拆单逻辑一个不高于墙前价的保底,金额拆分与平时单档一致。
    out = dict(cfg)
    low = min(float(center), float(cfg.get("min_daily_rate_pct", 0.0) or 0.0))
    out["min_daily_rate_pct"] = low
    out["absolute_min_daily_rate_pct"] = low
    out["mode_b_min_daily_rate_pct"] = low
    return out


def offers_follow_new_rules(offers: list, cfg: dict, center_now: float | None,
                           keep_below: float | None = None) -> bool:
    """已有未成交挂单是否已经符合新规则(用于进程重启后不再重复撤单重挂)。

    任一笔 > max_offer_size 或 < 保底 → 不符合。
    当前策略中心利率 R >= 0.0265 且挂单总额足以支撑三笔(>= 3 × 最小单笔)时,
    所有挂单都必须落在 [R, R+0.001] 内;否则视为旧规则留下的挂单(例如旧下沿 R-0.001)。
    """
    max_size = float(cfg.get("max_offer_size", 0) or 0)
    floor = offer_floor_pct(cfg)
    # 两段式保底:合法降到 [绝对下限 0.022%, 正常保底 0.026%) 的挂单不算「低于保底」,重启时不撤。
    low = hard_floor_pct(cfg) if floor_break_enabled(cfg) else floor
    rates = []
    total = 0.0
    floor_break_seen = False
    for o in offers:
        try:
            amt = abs(float(o[O_AMOUNT] or 0))
            rate = float(o[O_RATE]) * 100
        except (TypeError, ValueError, IndexError):
            return False
        if max_size and amt > max_size + 0.01:
            return False
        if rate < low - 1e-9:
            # 低于保底的 > 150 万基础墙生效时,低于 0.022% 的挂单不在重启时被一次性撤掉;
            # 高于墙前价的由 10 分钟重新对齐处理,已在墙前或更低的保持不动。
            if keep_below is None:
                return False
            floor_break_seen = True
        if rate < floor - 1e-9:
            floor_break_seen = True
        rates.append(rate)
        total += amt
    if floor_break_seen:
        # 有挂单处于两段式降价区间:不再按阶梯形状判定,避免把它们撤掉重挂回 0.026%
        return True
    if center_now is None:
        return True
    center = max(float(center_now), floor)
    rungs = ladder_rung_rates(center, cfg)
    min_size = float(cfg.get("min_offer_size", 150))
    if len(rungs) > 1 and total >= 3 * min_size - 1e-9:
        # 新分散规则:每笔都应落在 [R, R+0.001] 内。旧三档的 R-0.001 在区间外,会被撤掉重挂。
        # 随机结果可能碰巧相同,所以不要求出现两个不同利率。
        lo, hi = rungs[0], rungs[-1]
        if not all(lo - 1e-6 <= r <= hi + 1e-6 for r in rates):
            return False
    return True


def infer_ladder_center(oid: int, rate_now: float, offers: list, cfg: dict) -> float | None:
    """推断这笔挂单所属阶梯的中心利率 R;它不是阶梯的一部分时返回 None。

    优先用本进程记录的 OFFER_CENTER。进程重启后记录丢失,改为看簿上其它挂单:
    若自身与其它挂单的利率跨度不超过 0.001%,且最高利率 >= 0.0265%,
    则把中心估为 最高利率 - 0.001%(分散区间的下沿不会高于这个估计太多),
    并要求自身落在该估计中心的 [R, R+0.001] 内。没有其它挂单落在同一跨度内时,视为单档挂单。
    """
    known = OFFER_CENTER.get(oid)
    if known is not None:
        if ladder_rung_index(rate_now, known, cfg) is not None and len(ladder_rung_rates(known, cfg)) > 1:
            return float(known)
        return None
    others = []
    for o in offers:
        try:
            if int(o[O_ID]) != oid:
                others.append(float(o[O_RATE]) * 100)
        except (TypeError, ValueError, IndexError):
            continue
    group = [rate_now] + [x for x in others if abs(x - rate_now) <= 0.001 + 1e-6]
    if len(group) < 2:
        return None
    lo, hi = min(group), max(group)
    if hi - lo > 0.001 + 1e-6:
        return None
    cand = round(hi - 0.001, 8)
    if len(ladder_rung_rates(cand, cfg)) <= 1:
        return None
    if ladder_rung_index(rate_now, cand, cfg) is None:
        return None
    return cand


def run_currency(client: Bitfinex, currency: str, cfg: dict, dry_run: bool,
                 paused: bool = False, verbose: bool = True) -> None:
    symbol = f"f{currency}"
    now_ms = time.time() * 1000
    offers = client.auth(f"auth/r/funding/offers/{symbol}")
    live_ids = {int(o[O_ID]) for o in offers}
    for table in (OFFER_BORN, OFFER_MARKET, OFFER_START_RATE, OFFER_IDLE_SINCE, OFFER_AT_FLOOR_SINCE, OFFER_CENTER):  # 已成交/已取消的单不必再记
        for oid in [k for k in table if k not in live_ids]:
            table.pop(oid, None)

    # 暂停:只收回未成交挂单,不挂新单
    if paused:
        for offer in offers:
            log(f"{currency}: 取消挂单 #{offer[O_ID]} — {float(offer[O_AMOUNT]):.2f} @ "
                f"{float(offer[O_RATE]) * 100:.4f}%/日,暂停中,收回未成交挂单")
            if not dry_run:
                client.auth("auth/w/funding/offer/cancel", {"id": offer[O_ID]})
        log(f"{currency}: ⏸ 挂单已暂停 — 本轮收回 {len(offers)} 笔挂单,不再挂新单。"
            f"已成交的放贷会依原本天期(最长 {MAX_PERIOD_DAYS} 天)自然到期回流")
        return

    # 起挂价 = max(min(FRR, frr_cap_pct 0.045%), 累计卖盘深度价, 绝对保底 0.026%)。
    cfg = dict(cfg)
    frr_pct = funding_frr_daily_pct(client, symbol)
    book_raw = fetch_funding_book(client, symbol)
    book_p3: list | None = None
    p3_fetched = False
    depth_target = ask_depth_target(cfg)
    depth_book = book_raw
    depth_src = "P2"
    # 深度价:P2 卖盘满 250 档被截断、且 P2 卖盘累计不足深度门槛时,改用 P3 计算深度价。
    if (book_raw is not None and depth_target > 0
            and sum(1 for r in lender_ask_levels(book_raw)) >= BOOK_LEN
            and ask_cumulative_amount(book_raw) + 1e-9 < depth_target):
        book_p3 = fetch_funding_book(client, symbol, precision="P3")
        p3_fetched = True
        if book_p3 is not None:
            depth_book, depth_src = book_p3, "P3"
            log(f"{currency}: 深度参考价:P2 卖盘满 {BOOK_LEN} 档截断且累计 "
                f"{ask_cumulative_amount(book_raw):,.0f} 不足 {depth_target:,.0f},改用 P3 计算")
        else:
            log(f"{currency}: 深度参考价:P2 截断且累计不足 {depth_target:,.0f},P3 取不到,沿用 P2")
    depth_rate = (ask_depth_rate_from_book(depth_book, depth_target)
                  if depth_book is not None and depth_target > 0 else None)
    # 模式 A(升级版):0.001% 分桶 → 第一阶段找最近基础墙(基础墙上限 0.031%,含;高于则走模式 B)
    # → 第二阶段向上累计/真空区找目标墙(最高扫描到 0.045%,含)。
    scan = mode_a_scan(book_raw, cfg) if book_raw is not None else None
    wall = (scan["target_rate"], scan) if scan is not None and scan["target_rate"] is not None else None
    # 模式 A 的 P3 自动补扫:P2 卖盘满 250 档被截断、且 P2 上没找到目标墙时,改用更粗的 P3 再扫一次。
    # 模式 B 深度参考价始终用 P2。
    wall_book = book_raw
    wall_from_p3 = False
    if book_raw is not None and wall is None:
        p2_asks = sum(1 for r in book_raw if isinstance(r, (list, tuple)) and len(r) > 3
                      and isinstance(r[3], (int, float)) and r[3] > 0)
        if p2_asks >= BOOK_LEN:
            log(f"{currency}: 大墙检测:P2 卖盘满 {BOOK_LEN} 档截断且未找到目标墙，自动补扫 P3...")
            if not p3_fetched:
                book_p3 = fetch_funding_book(client, symbol, precision="P3")
                p3_fetched = True
            if book_p3 is None:
                log(f"{currency}: 大墙检测:P3 订单簿取不到,本轮沿用 P2 结果")
            else:
                scan_p3 = mode_a_scan(book_p3, cfg)
                if scan_p3["target_rate"] is not None:
                    scan, wall_book = scan_p3, book_p3
                    wall = (scan["target_rate"], scan)
                    wall_from_p3 = True
                    log(f"{currency}: 大墙检测:P3 补扫找到目标墙桶 {scan['target_rate']:.3f}%/日")
                else:
                    log(f"{currency}: 大墙检测:P3 补扫仍未找到目标墙({scan_p3['reason']})")
    # 2026-12-31:低于保底但 > 150 万的基础墙作为目标墙时,墙前价允许低于 0.026% / 0.022%。
    below_floor_fill = wall is not None and scan is not None and scan.get("path") == BELOW_FLOOR_FILL_PATH
    wall_rate_a = (wall_front_rate(wall[0], cfg, from_p3=wall_from_p3, allow_below_floor=below_floor_fill)
                   if wall is not None else None)
    if wall is not None and wall_from_p3:
        log(f"{currency}: 大墙检测:目标墙来自 P3,P3 向上取整补偿 -{wall_bucket_step_pct(cfg):.4f}%/日:"
            f"P3 目标墙桶 {wall[0]:.4f}% → 墙前 {wall_rate_a:.4f}%/日"
            f"(P2 路径本应为 {wall_front_rate(wall[0], cfg):.4f}%)")
    normal_floor = float(cfg.get("min_daily_rate_pct", 0.0))
    start_rate_now = mode_b_start_rate(depth_rate, cfg)  # 模式 B 起挂不再被 FRR 拉高
    cfg["preferred_daily_rate_pct"] = start_rate_now
    depth_s = "无" if depth_rate is None else f"{depth_rate:.6f}%/日"
    frr_s = "无" if frr_pct is None else f"{frr_pct:.6f}%/日 (年化 {frr_pct * 365:.2f}%)"
    log(f"{currency}: 深度参考价({depth_src} 卖盘累计 {ask_depth_target(cfg):,.0f}) {depth_s},"
        f"牌价 FRR {frr_s},本轮起始挂价 {start_rate_now:.6f}%/日"
        f" (APR {start_rate_now * 365:.2f}%),保底 {normal_floor:.4f}%/日")
    if book_raw is None or scan is None:
        log(f"{currency}: 大墙检测:订单簿不可用,本轮全部按模式 B")
    else:
        step = wall_bucket_step_pct(cfg)
        if scan["base_bucket"] is None:
            stage1 = f"第一阶段:无基础墙({scan['reason']})"
        else:
            stage1 = (f"第一阶段:基础墙桶 {scan['base_rate']:.3f}%/日"
                      f"(金额 {scan['base_amount']:,.0f})")
            if scan.get("base_trigger") == "cum":
                stage1 += (f",累计卖盘触发(从最低利率累计至该桶 "
                           f"{scan['base_cum_amount']:,.0f} >= wall_cum_base_amount)")
            if scan["start_bucket"] is not None:
                stage1 += f",第二阶段从 {scan['start_bucket'] * step:.3f}% 起向上扫"
        if wall is not None:
            if scan["path"] == "direct" and scan.get("base_trigger") == "cum":
                stage2 = (f"{scan['reason']}:累计卖盘 {scan['base_cum_amount']:,.0f},"
                          f"直接以基础墙桶 {scan['target_rate']:.3f}%/日 为目标墙,不进入第二阶段")
            elif scan["path"] == "direct":
                stage2 = (f"巨型墙直接插队:基础墙金额 {scan['base_amount']:,.0f} "
                          f">= wall_direct_front_min_amount,直接以基础墙桶 {scan['target_rate']:.3f}%/日 为目标墙,不进入第二阶段")
            elif scan["path"] == BELOW_FLOOR_FILL_PATH:
                stage2 = (f"基础墙金额 {scan['base_amount']:,.0f} > 150 万且低于保底,"
                          f"按用户规则直接以基础墙桶 {scan['target_rate']:.3f}%/日 为目标墙,优先成交")
            elif scan["path"] == "vacuum":
                stage2 = (f"第二阶段:真空区(截至桶 {scan['vacuum_at'] * step:.3f}% "
                          f"连续薄桶)→ 跳到桶 {scan['target_rate']:.3f}%/日")
            else:
                stage2 = (f"第二阶段:厚盘累计 {scan['cum_at_target']:,.0f} 达标,"
                          f"目标墙桶 {scan['target_rate']:.3f}%/日")
            log(f"{currency}: 大墙检测:{stage1};{stage2} → 模式 A 生效,"
                f"主仓挂墙前 {wall_rate_a:.6f}%/日,不降价")
        else:
            log(f"{currency}: 大墙检测:{stage1};{scan['reason']} → 全部按模式 B")

    # 死墙记忆:模式 A 没有目标墙,或目标墙前价已变成别的价位时清除。
    if book_raw is not None and (wall is None or wall_rate_a is None):
        DEAD_WALL_FRONT.pop(currency, None)
    elif currency in DEAD_WALL_FRONT and abs(DEAD_WALL_FRONT[currency] - float(wall_rate_a)) > 1e-6:
        log(f"{currency}: 目标墙前价已从死墙 {DEAD_WALL_FRONT[currency]:.4f}%/日 变为 {wall_rate_a:.4f}%/日,清除死墙记忆")
        DEAD_WALL_FRONT.pop(currency, None)

    # 新规则一次性重挂:本进程内该币种第一次运行时,撤掉全部已有未成交挂单,资金回到可用余额后按新规则重挂。
    if currency not in LADDER_MIGRATED:
        LADDER_MIGRATED.add(currency)
        mig_keep_below = float(wall_rate_a) if below_floor_fill and wall_rate_a is not None else None
        if offers and not offers_follow_new_rules(offers, cfg, wall_rate_a if wall is not None else start_rate_now,
                                                  keep_below=mig_keep_below):
            total_open = sum(abs(float(o[O_AMOUNT] or 0)) for o in offers)
            log(f"{currency}: 新规则上线,一次性撤掉已有未成交挂单 {len(offers)} 笔(合计 {total_open:.2f}),"
                f"按新规则重挂(单笔 <= {float(cfg.get('max_offer_size', 1500)):.0f},保底 {offer_floor_pct(cfg):.4f}%/日,阶梯)")
            for offer in offers:
                oid = int(offer[O_ID])
                log(f"{currency}: 新规则重挂,取消挂单 #{oid} — {amount_s(offer)} @ "
                    f"{float(offer[O_RATE]) * 100:.4f}%/日,{int(offer[O_PERIOD] or 0)} 天")
                if not dry_run:
                    client.auth("auth/w/funding/offer/cancel", {"id": oid})
                    time.sleep(0.5)
                for table in (OFFER_BORN, OFFER_MARKET, OFFER_START_RATE, OFFER_IDLE_SINCE,
                              OFFER_AT_FLOOR_SINCE, OFFER_CENTER):
                    table.pop(oid, None)
            cancelled_ids = {int(o[O_ID]) for o in offers}
            if not dry_run:
                time.sleep(1)
                got = client.auth(f"auth/r/funding/offers/{symbol}")
                offers = [o for o in got if int(o[O_ID]) not in cancelled_ids] if isinstance(got, list) else []
            else:
                offers = []
            DEAD_WALL_FRONT.pop(currency, None)

    # 已撮合贷款一律不动:已使用 credits 与未使用 loans 都不收回(recall_unused_loans 默认 false)。
    close_unused_loans_below_floor(client, symbol, currency, cfg, dry_run, depth_rate=depth_rate)

    fresh_bands, fills_by_period, book_asks, book_bids = load_pricing_market(client, symbol, cfg)
    if fresh_bands is not None:
        remember_bands(symbol, fresh_bands)
    bands, bands_mode = choose_pricing_bands(fresh_bands, _BANDS_CACHE.get(symbol))
    spike = spike_rate(client, symbol, cfg)
    # 清算价只在成交新鲜时计算;成交失败绝不用订单簿单独砸价。
    clearing = None
    live_bid = None
    if bands_mode == "fresh":
        fills7 = fills_by_period.get(REFERENCE_PERIOD_DAYS) or []
        live_bid = best_lend_bid(book_bids, cfg) if book_bids else None
        clearing = clearing_rate(fills7, book_asks, cfg, now_ms=now_ms, book_bids=book_bids)
    dest = destination_rate(clearing, cfg)
    clearing_by_market = {REFERENCE_PERIOD_DAYS: clearing} if clearing is not None else {}
    if bands_mode == "cached":
        log(f"{currency}: 近 1 小时无可用成交(或成交取不到),沿用进程内上一份成交带;"
            f"既有挂单仍按时间阶梯降价,不用清算价/订单簿定价")
    elif bands_mode == "none":
        log(f"{currency}: 近 1 小时无可用成交(或成交取不到)且尚无成交带缓存;"
            f"既有挂单仍按时间阶梯降价,不用清算价/订单簿定价(不退回订单簿)")
    if verbose and (any(bands.values()) or clearing is not None):
        src = "即时" if bands_mode == "fresh" else "缓存"
        desc = ", ".join(
            f"{p}天 {percentile(r, 40):.4f}~{percentile(r, 90):.4f}%/日({len(r)}笔)"
            for p, r in sorted(bands.items()) if r)
        extra = (f"清算 {clearing:.4f}%/日" if clearing is not None else "清算暂无")
        bid_s = (f",最佳bid {live_bid:.4f}%/日" if live_bid is not None else "")
        pref = cfg.get("preferred_daily_rate_pct")
        pref_s = (f",牌价起始 {float(pref):.4f}%/日" if pref not in (None, "") else "")
        log(f"{currency}: 成交带({src}) {desc};{extra}{bid_s}{pref_s},挂单目标 {dest:.4f}%/日"
            f"(下限 {float(cfg.get('min_daily_rate_pct', 0)):.4f}%/日);尖峰锁仓门槛 {spike:.4f}%/日")

    # 1. 既有挂单:依年龄递减目标价,偏高就撤单重挂(新单继承年龄);
    #    长天期闲置超过 switch_to_short_after_minutes 则改挂短天期回收。
    #    降价只看「在当前利率上挂了多久」与深度参考价,与近 1 小时有没有 30 天期成交无关
    #    (bands_mode 为 cached/none 时照样按时间降价)。
    #    市场切换与利率重挂共用一次 cancel/submit,避免双撤。
    tol = float(cfg.get("reprice_tolerance_pct", 0.5)) / 100
    normal_floor = float(cfg.get("min_daily_rate_pct", 0.0))
    repriced: set[int] = set()
    ladder_rebuild_ids: set[int] = set()
    for offer in offers:
        oid = int(offer[O_ID])
        rate_now = float(offer[O_RATE]) * 100
        try:
            raw_period = int(offer[O_PERIOD] or MAX_PERIOD_DAYS)
        except (TypeError, ValueError):
            raw_period = MAX_PERIOD_DAYS
        market = OFFER_MARKET.get(oid, clamp_period(raw_period))
        # 第一次见到的单:以当前利率为起点;出生时间用交易所 created_ms,
        # 这样 340 分钟长跑换进程后,2h 降价与 24h 下限计时都不会被清零。
        # (每降一档 Bitfinex 会换新单,created_ms=降价时刻、rate=已降利率,
        #  因此 age=now-created 正好是「在当前利率上挂了多久」。)
        created_ms = offer_created_ms(offer, now_ms)
        if oid not in OFFER_START_RATE:
            OFFER_START_RATE[oid] = rate_now
            OFFER_BORN[oid] = created_ms
            if rate_now <= normal_floor + 1e-9:
                OFFER_AT_FLOOR_SINCE.setdefault(oid, created_ms)
        born = OFFER_BORN.setdefault(oid, created_ms)
        start_rate = OFFER_START_RATE[oid]
        age_min = (now_ms - born) / 60_000
        idle_since = idle_since_ms(offer, oid, now_ms)
        idle_min = max(0.0, (now_ms - idle_since) / 60_000)
        # 24h 从到达正常下限起算:已在/低于下限则记下起点;高于下限则清掉
        if rate_now <= normal_floor + 1e-9:
            OFFER_AT_FLOOR_SINCE.setdefault(oid, created_ms)
            floor_since = OFFER_AT_FLOOR_SINCE[oid]
            floor_idle_min = max(0.0, (now_ms - floor_since) / 60_000)
        else:
            OFFER_AT_FLOOR_SINCE.pop(oid, None)
            floor_since = None
            floor_idle_min = 0.0
        # 市场切换依赖成交带;非 fresh(cached/none)时只做时间阶梯降价,不因缓存带改市场
        if bands_mode == "fresh":
            switch = should_switch_to_short(age_min, market, bands, cfg)
            restore_to = restore_long_market(market, bands, cfg)
        else:
            switch, restore_to = False, None
        if switch:
            short = short_market(bands)
            if short is None:
                continue
            market = short
        elif restore_to is not None:
            market = restore_to
        # 最长天期清算价;没有清算时仍按阶梯挂价,绝不因成交失败改用订单簿砸价
        market_clearing = clearing if market >= MAX_PERIOD_DAYS else clearing
        # 在「当前利率」上挂了多久。降价重挂后出生时间重置为当下,每档至少间隔
        # rate_step_minutes;零头并单继承原出生时间;进程重启后用交易所创建时间播种。
        step_age_min = (now_ms - born) / 60_000
        # 模式 A:墙前挂单守候 / 120 分钟死墙超时 / 每 10 分钟按最新目标墙重新对齐。
        # 年龄按交易所挂单创建时间计算,长跑重启后同样成立。
        wall_age_min = max(0.0, (now_ms - created_ms) / 60_000)
        mode_a_retarget = False
        dead_wall_step = None  # "timeout"=刚超时立即降;"continue"=死墙降价途中
        # 阶梯:这笔挂单若是「以当前墙前价为中心」的某一档,视同守在墙前。
        on_wall_ladder = (wall is not None and wall_rate_a is not None
                          and ladder_rung_index(rate_now, float(wall_rate_a), cfg) is not None)
        fill_hold = False
        fill_move = False
        if below_floor_fill and wall is not None and wall_rate_a is not None:
            # 低于保底的 > 150 万基础墙:已在墙前或更低的挂单保持不动(不抬回 0.026/0.022,不做死墙降价);
            # 高于墙前价的挂单按原有 10 分钟重新对齐节奏撤下,由新资金逻辑按墙前价单档重挂。
            if rate_now <= float(wall_rate_a) + 1e-6:
                if verbose:
                    log(f"{currency}: 挂单 #{oid} {amount_s(offer)} @ {rate_now:.4f}%/日 已在 > 150 万基础墙前 "
                        f"{wall_rate_a:.4f}%/日或更低,保持不动")
                continue
            rescan = wall_rescan_minutes(cfg)
            if rescan > 0 and wall_age_min + 1e-9 >= rescan:
                fill_move = True
                log(f"{currency}: 挂单 #{oid} {amount_s(offer)} @ {rate_now:.4f}%/日 高于 > 150 万基础墙前价 "
                    f"{wall_rate_a:.4f}%/日,已挂 {wall_age_min:.0f} 分钟,撤下后改挂墙前优先成交")
            else:
                fill_hold = True
                if verbose:
                    log(f"{currency}: 挂单 #{oid} @ {rate_now:.4f}%/日 高于 > 150 万基础墙前价 "
                        f"{wall_rate_a:.4f}%/日,未满 {rescan:.0f} 分钟,暂不重新对齐")
        elif wall is not None and wall_rate_a is not None:
            floor_break_ready = (
                rate_now <= normal_floor + 1e-9
                and floor_break_next_rate(rate_now, wall_age_min, cfg) is not None)
            if (on_wall_ladder or abs(rate_now - wall_rate_a) <= 1e-6) and not floor_break_ready:
                if not wall_hold_timed_out(wall_age_min, cfg):
                    if verbose:
                        log(f"{currency}: 挂单 #{oid} {amount_s(offer)} @ {rate_now:.4f}%/日 守在大墙前(模式 A),"
                            f"大墙仍在,已守 {wall_age_min:.0f}/{wall_hold_max_minutes(cfg):.0f} 分钟,不降价")
                    continue
                DEAD_WALL_FRONT[currency] = float(wall_rate_a)
                dead_wall_step = "timeout"
                log(f"{currency}: 挂单 #{oid} {amount_s(offer)} @ {rate_now:.4f}%/日 守在大墙前已 {wall_age_min:.0f} 分钟"
                    f"(>= {wall_hold_max_minutes(cfg):.0f}),死墙超时释放,从当前利率直接降价(不回到深度价,不夹深度价)")
            else:
                dead = DEAD_WALL_FRONT.get(currency)
                dead_same = dead is not None and abs(dead - float(wall_rate_a)) <= 1e-6
                rescan = wall_rescan_minutes(cfg)
                if dead_same:
                    dead_wall_step = "continue"
                    if verbose:
                        log(f"{currency}: 挂单 #{oid} @ {rate_now:.4f}%/日 不回到刚超时的死墙前价 "
                            f"{wall_rate_a:.4f}%/日,继续死墙降价(每 {rate_step_minutes(cfg):.0f} 分钟降 "
                            f"{rate_step_pct(cfg):.4f}%,只以保底为下限)")
                elif rescan > 0 and wall_age_min + 1e-9 >= rescan:
                    mode_a_retarget = True
        ladder_center = None  # 这笔挂单所属阶梯的中心利率;None 表示按单档处理
        rebuild_ladder = False
        if fill_hold:
            continue
        if fill_move:
            target = float(wall_rate_a)
            rebuild_ladder = True
        elif mode_a_retarget:
            target = float(wall_rate_a)
            rebuild_ladder = True
        elif dead_wall_step is not None:
            if dead_wall_step == "timeout" and on_wall_ladder:
                ladder_center = float(wall_rate_a)
            else:
                ladder_center = infer_ladder_center(oid, rate_now, offers, cfg)
            base = ladder_center if ladder_center is not None else rate_now
            new_center = dead_wall_step_target(base, step_age_min, cfg,
                                               immediate=(dead_wall_step == "timeout"))
            if ladder_center is not None:
                target = ladder_shifted_rate(rate_now, ladder_center, new_center, cfg)
            else:
                target = new_center
        else:
            ladder_center = infer_ladder_center(oid, rate_now, offers, cfg)
            base = ladder_center if ladder_center is not None else rate_now
            new_center = depth_step_target(base, step_age_min, depth_rate, cfg)
            if ladder_center is not None:
                target = ladder_shifted_rate(rate_now, ladder_center, new_center, cfg)
            else:
                target = new_center
        # 两段式保底(正常保底 0.026% → 绝对下限 0.022%)。
        # 计时用交易所创建时间 wall_age_min =「在当前利率上挂了多久」,跨长跑重启不丢。
        if floor_break_enabled(cfg) and not (fill_move or fill_hold):
            hard = hard_floor_pct(cfg)
            # 低于绝对下限 0.022% 的挂单不属于两段式区间,仍按原逻辑抬回正常保底 0.026%
            if hard - 1e-9 <= rate_now <= normal_floor + 1e-9:
                recovered = (mode_a_retarget and wall_rate_a is not None
                             and float(wall_rate_a) > normal_floor + 1e-9)
                if not recovered:
                    # 防回弹:模式 A 墙前价仍 <= 0.026%(或模式 B)时,不抬回、不重建阶梯
                    rebuild_ladder = False
                    nxt = floor_break_next_rate(rate_now, wall_age_min, cfg)
                    if nxt is not None:
                        target = nxt
                        log(f"{currency}: 挂单 #{oid} {amount_s(offer)} @ {rate_now:.4f}%/日 在当前利率已挂 "
                            f"{wall_age_min:.0f} 分钟仍未成交,两段式保底降到 {nxt:.4f}%/日"
                            f"(绝对下限 {hard:.4f}%/日)")
                    else:
                        target = rate_now
        # 天期只由挂单利率决定,旧的「改挂短/长天期市场」不再单独触发撤单重挂,
        # 否则会在利率不变时反复撤单并把 40 分钟降价计时清零。
        if abs(target - rate_now) <= 1e-9 and not rebuild_ladder:
            if ladder_center is not None and oid not in OFFER_CENTER:
                OFFER_CENTER[oid] = ladder_center
            continue
        # 利率确实要变时直接重挂,不受 reprice_tolerance_pct 相对容差压制
        # (高利率下 0.0008 的降幅可能小于 0.5% 相对容差)。
        amount = abs(float(offer[O_AMOUNT]))
        period = pick_period(target, market, spike, cfg)
        dest_now = destination_rate(market_clearing, cfg, age_min, floor_idle_min)
        # 利率真的向上调时才重置起点与计时;向下或不变时继承年龄与「到达下限」时间。
        # 每次重挂都从当前利率重新计 40 分钟;新起始价记为重挂后的利率。
        new_born, new_start, new_idle = now_ms, target, idle_since
        new_floor = None
        if amount < float(cfg.get("min_offer_size", 150)):  # 部分成交剩的零头,收回并入新资金
            log(f"{currency}: 收回 #{oid} — 剩 {amount:.2f} 不足最小额,并入可用资金重挂")
        elif switch:
            log(f"{currency}: 改挂短天期 #{oid} — {amount:.2f} 已挂 {age_min:.0f} 分钟,"
                f"{rate_now:.4f} → {target:.4f}%/日 (APR {target * 365:.1f}%),{period} 天"
                f"(依 {market} 天期市场)")
        elif restore_to is not None:
            log(f"{currency}: 改挂回长天期 #{oid} — {amount:.2f} 已挂 {age_min:.0f} 分钟,"
                f"{rate_now:.4f} → {target:.4f}%/日 (APR {target * 365:.1f}%),{period} 天"
                f"(依 {market} 天期市场;已关闭短天期切换)")
        else:
            log(f"{currency}: 重挂 #{oid} — {amount:.2f} 已挂 {age_min:.0f} 分钟,"
                f"{rate_now:.4f} → {target:.4f}%/日 (APR {target * 365:.1f}%),{period} 天")
        if not dry_run:
            client.auth("auth/w/funding/offer/cancel", {"id": oid})
            time.sleep(1)  # 等取消后的资金回到可用余额
            if amount >= float(cfg.get("min_offer_size", 150)) and not rebuild_ladder:
                new_id = submit_offer(client, symbol, amount, target, period, dry_run,
                                      born_ms=new_born, market=market, start_rate=new_start,
                                      idle_ms=new_idle, floor_ms=new_floor)
                if new_id is not None and ladder_center is not None:
                    shifted_center = max(float(new_center), offer_floor_pct(cfg))
                    if len(ladder_rung_rates(shifted_center, cfg)) > 1:
                        OFFER_CENTER[new_id] = shifted_center
        if rebuild_ladder:
            # 重新对齐到墙前价 / 改成阶梯:撤单后资金回到可用余额,由下面的新资金逻辑按阶梯重挂
            ladder_rebuild_ids.add(oid)
        OFFER_BORN.pop(oid, None)
        OFFER_MARKET.pop(oid, None)
        OFFER_START_RATE.pop(oid, None)
        OFFER_IDLE_SINCE.pop(oid, None)
        OFFER_AT_FLOOR_SINCE.pop(oid, None)
        OFFER_CENTER.pop(oid, None)
        repriced.add(oid)

    # 2. 可用资金;零头不足最小额时,偶尔撤回最新一笔挂单并入。
    #    不能每分钟都撤:会丢掉簿上排队位置,且若清掉 OFFER_BORN,新单会从高分位重来。
    #    取整残留(< min_dust_consolidate_size,默认 5)永不并单,避免把已降价挂单打回 FRR。
    available = funding_available(client, currency) - float(cfg.get("reserve_amount", 0))
    min_size = float(cfg.get("min_offer_size", 150))
    min_dust = min_dust_consolidate_size(cfg)
    live = [o for o in offers if int(o[O_ID]) not in repriced]
    inherit_born: float | None = None
    inherit_market = 0
    inherit_start: float | None = None
    inherit_idle: float | None = None
    inherit_floor: float | None = None
    inherit_rate: float | None = None  # 被撤单当时的日利率%;并入重挂不得回到 FRR
    dust_interval = dust_interval_seconds(cfg)
    now = time.time()
    dust_enabled = bool(cfg.get("consolidate_dust", True))
    dust_candidate = (min_dust <= available < min_size) and bool(live) and dust_enabled
    # 进程内第一次见到零头:只启动计时,本轮不撤,保住簿上排队位置
    if dust_candidate and currency not in LAST_DUST_AT:
        LAST_DUST_AT[currency] = now
    if should_consolidate_dust(
        available, min_size, bool(live), dust_enabled,
        LAST_DUST_AT.get(currency, 0.0), now, dust_interval, min_dust=min_dust,
    ):
        youngest = max(live, key=lambda o: OFFER_BORN.get(int(o[O_ID]), o[O_MTS_CREATED]))
        yid = int(youngest[O_ID])
        inherit_born = OFFER_BORN.get(yid, float(youngest[O_MTS_CREATED] or now * 1000))
        try:
            yperiod = int(youngest[O_PERIOD] or MAX_PERIOD_DAYS)
        except (TypeError, ValueError):
            yperiod = MAX_PERIOD_DAYS
        inherit_market = OFFER_MARKET.get(yid, clamp_period(yperiod))
        inherit_start = OFFER_START_RATE.get(yid)
        inherit_idle = idle_since_ms(youngest, yid, now * 1000)
        inherit_floor = OFFER_AT_FLOOR_SINCE.get(yid)
        inherit_rate = float(youngest[O_RATE]) * 100  # 当前已衰减利率,绝不用 FRR 重挂
        if inherit_start is None:
            inherit_start = inherit_rate
        log(f"{currency}: 零头 {format_dust_amount(available)} 不足最小额,撤回挂单 #{yid}"
            f"({abs(float(youngest[O_AMOUNT])):.2f})并入后一起重挂"
            f"(保留原挂单年龄 {(now * 1000 - inherit_born) / 60_000:.0f} 分钟,"
            f"利率 {inherit_rate:.4f}%/日)")
        if not dry_run:
            client.auth("auth/w/funding/offer/cancel", {"id": yid})
            time.sleep(1)  # 等取消后的资金回到可用余额
            available = funding_available(client, currency) - float(cfg.get("reserve_amount", 0))
        else:
            available += abs(float(youngest[O_AMOUNT]))
        OFFER_BORN.pop(yid, None)
        OFFER_MARKET.pop(yid, None)
        OFFER_START_RATE.pop(yid, None)
        OFFER_IDLE_SINCE.pop(yid, None)
        OFFER_AT_FLOOR_SINCE.pop(yid, None)
        OFFER_CENTER.pop(yid, None)
        LAST_DUST_AT[currency] = now
    elif dust_candidate:
        wait_m = max(0.0, (dust_interval - (now - LAST_DUST_AT.get(currency, 0.0))) / 60.0)
        if verbose:
            log(f"{currency}: 零头 {format_dust_amount(available)} 不足最小额,距上次并单不足"
                f" {dust_interval / 60:.0f} 分钟(约再等 {wait_m:.0f} 分钟),本轮不撤单保排队")
    elif dust_enabled and bool(live) and 0 < available < min_dust:
        if verbose:
            log(f"{currency}: 可用 {format_dust_amount(available)} 低于并单门槛 "
                f"{min_dust:.2f},不撤单(避免把已降价挂单打回 FRR)")

    max_lend = float(cfg.get("max_lend_amount", 0))
    if max_lend > 0 and available >= min_size:  # 总放贷上限:已投入加上这轮要挂的不超过它
        deployed = deployed_amount(client, symbol)
        room = max(0.0, max_lend - deployed)
        if room < available:
            log(f"{currency}: 放贷上限 {max_lend:.2f},已投入 {deployed:.2f},"
                f"本轮最多再挂 {room:.2f}(其余留在钱包不动)")
            available = room
    if available < min_size:
        if verbose:
            log(f"{currency}: 可挂出资金 {available:.2f},不足最小挂单额 {min_size:.0f},本轮不挂新单"
                f"(挂单中 {len(offers)} 笔)")
        return

    # 3. 新资金:每笔在各市场中挑目标价最高者。
    #    刚做完零头并单时,第一笔继承被撤单的出生时间与定价市场,递减定价才不会重来。
    # 若本轮没有算到清算价(成交失败),新单仍按用户下限挂,不用订单簿最优价。
    plan_clearing = clearing_by_market or {REFERENCE_PERIOD_DAYS: None}
    # 95% 主仓 / 5% 狙击仓:有模式 A 目标墙时,狙击仓剩余额度内的新资金走模式 B,其余走模式 A 墙前;
    # 没有目标墙时全部走模式 B。
    portions: list[tuple[float, str, float | None]] = []  # (金额, 模式标签, 固定利率或 None=模式 B)
    if wall is not None and book_raw is not None and sniper_pct(cfg) > 0:
        live_after = live_offers_or_snapshot(client, symbol, offers, repriced, dry_run)
        non_wall_open = 0.0
        for o in live_after:
            try:
                if not is_wall_front_offer(float(o[O_RATE]) * 100, book_raw, cfg):
                    non_wall_open += abs(float(o[O_AMOUNT] or 0))
            except (TypeError, ValueError, IndexError):
                continue
        total_capital = currency_total_capital(client, symbol, live_after, available)
        sniper_amt, main_amt = split_sniper_main(available, total_capital, non_wall_open, cfg)
        quota = sniper_pct(cfg) * total_capital
        log(f"{currency}: 大墙模式分配:总资金 {total_capital:,.2f},狙击仓额度 {quota:,.2f},"
            f"非墙前挂单已占 {non_wall_open:,.2f};本轮可用 {available:.2f} → "
            f"狙击仓(模式 B) {sniper_amt:.2f},主仓(模式 A 墙前) {main_amt:.2f}")
        if sniper_amt > 0:
            portions.append((sniper_amt, "狙击仓·模式 B", None))
        if main_amt > 0:
            portions.append((main_amt, "主仓·模式 A 墙前", wall_rate_a))
    else:
        portions.append((available, "主仓·模式 A 墙前" if wall is not None else "模式 B",
                         wall_rate_a if wall is not None else None))

    plan: list[tuple[float, float, int, int, str]] = []
    plan_centers: list[float | None] = []
    for part_amount, label, fixed_rate in portions:
        base_plan = plan_new_offers(
            part_amount, bands or {REFERENCE_PERIOD_DAYS: [dest]}, spike, cfg,
            clearing_by_market=plan_clearing)
        if not base_plan:
            continue
        market0 = base_plan[0][3]
        center = float(fixed_rate) if fixed_rate is not None else float(base_plan[0][1])
        fill_front = below_floor_fill and fixed_rate is not None and wall_rate_a is not None
        if not fill_front:
            center = max(center, offer_floor_pct(cfg))
        # 零头并单:沿用被撤挂单当时的利率,按单档挂回,不重新展开阶梯(避免把某一档挪成新的中心)
        if inherit_rate is not None and fill_front:
            # 零头并单也挂到 > 150 万基础墙前,不沿用旧利率、不抬回保底。
            for amount, _r in plan_ladder_offers(part_amount, center, _below_floor_ladder_cfg(cfg, center)):
                plan.append((amount, center, pick_period(center, market0, spike, cfg), market0, label))
                plan_centers.append(None)
            continue
        if inherit_rate is not None:
            rate_keep = max(float(inherit_rate), offer_floor_pct(cfg))
            if (floor_break_enabled(cfg)
                    and hard_floor_pct(cfg) - 1e-9 <= float(inherit_rate) < offer_floor_pct(cfg) - 1e-9):
                # 两段式保底已降到 0.026% 以下的挂单,零头并单后保持原利率
                rate_keep = float(inherit_rate)
            for amount in split_amount(part_amount, cfg):
                plan.append((amount, rate_keep, pick_period(rate_keep, market0, spike, cfg), market0, label))
                plan_centers.append(None)
            continue
        if fill_front:
            # 墙前价低于 0.0265%:单档挂墙前价,不套阶梯、不抬回保底。
            for amount, _r in plan_ladder_offers(part_amount, center, _below_floor_ladder_cfg(cfg, center)):
                plan.append((amount, center, pick_period(center, market0, spike, cfg), market0, label))
                plan_centers.append(None)
            continue
        rungs = ladder_rung_rates(center, cfg)
        for amount, rate_pct in plan_ladder_offers(part_amount, center, cfg):
            plan.append((amount, rate_pct, pick_period(rate_pct, market0, spike, cfg), market0, label))
            plan_centers.append(center if len(rungs) > 1 else None)
    log(f"{currency}: 可挂出资金 {available:.2f},拆成 {len(plan)} 笔")
    for i, (amount, rate_pct, period, market, label) in enumerate(plan):
        center_i = plan_centers[i] if i < len(plan_centers) else None
        born = inherit_born if i == 0 and inherit_born is not None else None
        mkt = inherit_market if born is not None and inherit_market else market
        start = inherit_start if i == 0 and inherit_start is not None else rate_pct
        idle = inherit_idle if i == 0 and inherit_idle is not None else None
        floor = inherit_floor if i == 0 and inherit_floor is not None else None
        if inherit_rate is not None and start is None:
            start = rate_pct
        log(f"{currency}: 挂单 {amount:.2f} @ {rate_pct:.4f}%/日 (APR {rate_pct * 365:.1f}%),"
            f"{period} 天(依 {mkt} 天期市场定价)[{label}]"
            + ("(继承并单前年龄与利率)" if born is not None else ""))
        new_id = submit_offer(client, symbol, amount, rate_pct, period, dry_run,
                              born_ms=born, market=mkt, start_rate=start, idle_ms=idle,
                              floor_ms=floor)
        if new_id is not None and center_i is not None:
            OFFER_CENTER[new_id] = float(center_i)


# ----------------------------------------------------------------------------
# 主流程(单次 / 长跑)
# ----------------------------------------------------------------------------
def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=SCRIPT_DIR, check=False,
                          capture_output=True, text=True)


def pull_remote_config() -> None:
    """长跑中拉取 origin/master 上的 config.json,让网页提交的参数能生效。

    不再 rebase 整个分支、也不再把看板资料 commit 回仓库;公开站由 Actions
    在作业结束时用 upload-pages-artifact / deploy-pages 发布。
    """
    fetch = _git("fetch", "origin", "master")
    if fetch.returncode != 0:
        log(f"拉取 origin/master 失败: {(fetch.stderr or fetch.stdout or '').strip()}")
        return
    checkout = _git("checkout", "origin/master", "--", "config.json")
    if checkout.returncode != 0:
        log(f"更新 config.json 失败: {(checkout.stderr or checkout.stdout or '').strip()}")


def publish_dashboard() -> None:
    """长跑模式下写出本地 dashboard/,并可由调用方请求 pages-dashboard 部署。

    同时尝试拉取远程 config.json。本地档不会直接变成公开站;公开站由
    pages-dashboard 工作流拉账户并部署,作业结束时也会再上传一次。
    """
    pull_remote_config()
    env = dict(os.environ, BOT_EXIT="0")
    src = str(SCRIPT_DIR / "src")
    env["PYTHONPATH"] = src + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    subprocess.run(
        [sys.executable, "-m", "lending.publish"],
        check=False, env=env, cwd=SCRIPT_DIR,
    )


def run_once(client: Bitfinex, config: dict, dry_run: bool, verbose: bool) -> bool:
    paused_all = bool(config.get("paused"))
    if paused_all and verbose:
        log("⏸ 全域暂停(config.json 的 paused=true):只收回挂单,不挂新单")
    failed = False
    for currency, cfg in config.get("currencies", {}).items():
        if not cfg.get("enabled"):
            if verbose:
                log(f"{currency}: 未启用,跳过")
            continue
        try:
            run_currency(client, currency, cfg, dry_run, paused_all or bool(cfg.get("paused")), verbose)
        except Exception as exc:  # noqa: BLE001 — 单一币别失败不该中断其他币别
            failed = True
            log(f"{currency}: 失败 — {exc}")
    return failed


def load_config() -> dict:
    path = Path(os.environ.get("CONFIG_PATH") or SCRIPT_DIR / "config.json")
    return json.loads(path.read_text(encoding="utf-8"))


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv(SCRIPT_DIR / ".env")

    key = os.environ.get("BFX_API_KEY", "")
    secret = os.environ.get("BFX_API_SECRET", "")
    dry_run = os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes")
    if not key or not secret:
        log("错误: 请设定 BFX_API_KEY / BFX_API_SECRET 环境变量")
        return 1
    if dry_run:
        log("DRY_RUN 模式:只显示动作,不会真的下单")

    client = Bitfinex(key, secret)
    config = load_config()
    loop_minutes = float(os.environ.get("LOOP_MINUTES", 0) or 0)
    interval = float(os.environ.get("LOOP_INTERVAL_SECONDS", config.get("loop_interval_seconds", 60)))
    publish_every = float(config.get("publish_every_minutes", 15)) * 60
    publish_in_loop = os.environ.get("PUBLISH_IN_LOOP", "").lower() in ("1", "true", "yes")

    if loop_minutes <= 0:
        return 1 if run_once(client, config, dry_run, verbose=True) else 0

    log(f"长跑模式:接下来 {loop_minutes:.0f} 分钟内每 {interval:.0f} 秒检查一次"
        f"(挂单天期上限 {MAX_PERIOD_DAYS} 天)")
    deadline = time.time() + loop_minutes * 60
    last_verbose = last_publish = 0.0
    last_book_fp = None
    failed = False
    # Actions 取消作业会发 SIGTERM;不要把它当成策略失败(退出码非 0 → 看板「最近失败」)
    stop = {"flag": False}

    def _request_stop(signum, _frame) -> None:
        stop["flag"] = True
        log(f"收到信号 {signum},本轮结束后正常退出")

    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)

    try:
        while True:
            started = time.time()
            verbose = started - last_verbose >= publish_every
            if verbose:
                last_verbose = started
                config = load_config()  # 让长跑中改 config.json(例如 paused)也能生效
            failed = run_once(client, config, dry_run, verbose)
            if publish_in_loop:
                book_changed = False
                try:
                    enabled = [
                        ccy for ccy, cfg in config.get("currencies", {}).items()
                        if cfg.get("enabled")
                    ]
                    fingerprint = book_fingerprint(client, enabled)
                    book_changed = last_book_fp is not None and fingerprint != last_book_fp
                    last_book_fp = fingerprint
                except Exception as exc:  # noqa: BLE001 — 侦测失败仍按定时发布
                    log(f"读取借贷账面失败,本轮按定时发布 — {exc}")
                due = last_publish == 0 or started - last_publish >= publish_every
                if book_changed or due:
                    last_publish = started
                    try:
                        publish_dashboard()
                    except Exception as exc:  # noqa: BLE001 — 发布失败不该中断放贷
                        log(f"发布仪表板失败 — {exc}")
                    else:
                        reason = "book-change" if book_changed else "fallback"
                        try:
                            if trigger_pages_dashboard(reason=reason, run=latest_local_run()):
                                log(f"已请求刷新公开看板({reason})")
                        except Exception as exc:  # noqa: BLE001
                            log(f"请求刷新公开看板失败 — {exc}")
            if stop["flag"]:
                log("已响应停止信号,正常结束")
                return 0
            if time.time() + interval > deadline:
                break
            time.sleep(max(1.0, interval - (time.time() - started)))
    except KeyboardInterrupt:
        log("收到 KeyboardInterrupt,正常结束")
        return 0
    log("长跑结束" + ("(最后一轮有错误)" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
