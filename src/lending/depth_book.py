#!/usr/bin/env python3
"""看板「挂单深度」:公开资金盘卖盘(出借挂单)按 0.001%/日 分档。

只读公开接口,不参与挂单策略。
"""
from __future__ import annotations

import math
import time
from decimal import Decimal, ROUND_FLOOR

import requests

BOOK_BASE = "https://api-pub.bitfinex.com/v2/book"
BOOK_LEN = 250
BUCKET_PCT = Decimal("0.001")
MAX_BUCKET_PCT = Decimal("0.06")
DEPTH_SYMBOLS = {"UST": "fUST", "USD": "fUSD"}
# 聚合精度会把利率向上取整到固定步长(以日利率% 计):P2 约 0.0001,P3 约 0.001。
# 只接上「利率 > 上一层最高利率 + 步长」的档位,避免接缝处重复计算。
_EXTEND = (("P2", 0.0001), ("P3", 0.001))
_UA = {"User-Agent": "Mozilla/5.0"}


def fetch_public_book(symbol: str, precision: str, timeout: int = 20) -> list:
    resp = requests.get(
        f"{BOOK_BASE}/{symbol}/{precision}",
        params={"len": BOOK_LEN},
        headers=_UA,
        timeout=timeout,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"book {symbol}/{precision} HTTP {resp.status_code}")
    data = resp.json()
    if not isinstance(data, list) or (data and not isinstance(data[0], list)):
        raise RuntimeError(f"book {symbol}/{precision} 返回异常: {str(data)[:120]}")
    return data


def ask_levels(raw: list) -> list[tuple[float, float]]:
    """卖盘(出借挂单):AMOUNT > 0。返回 [(日利率小数, 数量)]。"""
    out: list[tuple[float, float]] = []
    for row in raw or []:
        if not isinstance(row, (list, tuple)) or len(row) < 4:
            continue
        try:
            rate = float(row[0])
            amount = float(row[3])
        except (TypeError, ValueError):
            continue
        if amount > 0 and rate > 0 and math.isfinite(rate) and math.isfinite(amount):
            out.append((rate, amount))
    return out


def bucket_start_pct(rate_decimal: float) -> Decimal:
    pct = Decimal(str(rate_decimal)) * 100
    idx = (pct / BUCKET_PCT).to_integral_value(rounding=ROUND_FLOOR)
    return (idx * BUCKET_PCT).quantize(Decimal("0.001"))


def bucket_asks(levels: list[tuple[float, float]]) -> list[dict]:
    sums: dict[Decimal, float] = {}
    for rate, amount in levels:
        key = bucket_start_pct(rate)
        # 最高显示 0.06% 档:[0.06%, 0.061%)
        if key > MAX_BUCKET_PCT:
            continue
        sums[key] = sums.get(key, 0.0) + amount
    rows: list[dict] = []
    cum = 0.0
    for key in sorted(sums):
        cum += sums[key]
        rows.append({
            "rate_pct": float(key),
            "amount": round(sums[key], 2),
            "cumulative": round(cum, 2),
        })
    return rows


def collect_asks(symbol: str, fetch=fetch_public_book) -> tuple[list[tuple[float, float]], list[str]]:
    """先取 P1(细),若满 250 档被截断,再用 P2、P3 接上更高利率的部分。"""
    raw = fetch(symbol, "P1")
    levels = ask_levels(raw)
    used = ["P1"]
    if len(levels) < BOOK_LEN:
        return levels, used
    top = max(r for r, _ in levels)
    for precision, step_pct in _EXTEND:
        try:
            more = ask_levels(fetch(symbol, precision))
        except Exception as exc:  # noqa: BLE001 — 接不上就保留已有部分
            print(f"{symbol}: 取 {precision} 盘口失败 — {exc}")
            break
        cutoff = top + step_pct / 100 * 1.0001
        extra = [(r, a) for r, a in more if r > cutoff]
        if extra:
            levels = levels + extra
            used.append(precision)
            top = max(top, max(r for r, _ in extra))
        if len(more) < BOOK_LEN:
            break
    return levels, used


def funding_depth_snapshot(fetch=fetch_public_book) -> dict:
    out: dict = {"bucket_pct": float(BUCKET_PCT), "max_bucket_pct": float(MAX_BUCKET_PCT), "fetched_ms": int(time.time() * 1000), "currencies": {}}
    for ccy, symbol in DEPTH_SYMBOLS.items():
        try:
            levels, used = collect_asks(symbol, fetch)
            if not levels:
                raise RuntimeError("卖盘为空")
            shown = [(r, a) for r, a in levels if bucket_start_pct(r) <= MAX_BUCKET_PCT]
            out["currencies"][ccy] = {
                "ok": True,
                "symbol": symbol,
                "precision": "+".join(used),
                "ask_levels": len(shown),
                "total": round(sum(a for _, a in shown), 2),
                "max_rate_pct": round(max(r for r, _ in shown) * 100, 6) if shown else None,
                "buckets": bucket_asks(shown),
            }
        except Exception as exc:  # noqa: BLE001 — 盘口失败不影响看板其余部分
            print(f"{symbol}: 取挂单深度失败 — {exc}")
            out["currencies"][ccy] = {"ok": False, "symbol": symbol, "error": str(exc)[:200]}
    return out
