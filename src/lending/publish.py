#!/usr/bin/env python3
"""产生 GitHub Pages 输出目录 dashboard/:写入 data.json,并把 src/web 的前端源同步过去。

内容:
  - Bitfinex 帐户状态(与本机仪表板相同,重用 dashboard.summary)
  - bot_run.log:这一轮机器人的输出(由 workflow 产生)
  - 既有执行纪录(先读本地 dashboard/data.json,没有则从线上看板抓;保留最近 MAX_RUNS 笔)

注意:这份档案是**明文**的,任何人打开 GitHub Pages 都看得到余额与收益。
这是刻意的选择(看板公开)。若要改回加密,见 README。


环境变数:BFX_API_KEY / BFX_API_SECRET / BOT_EXIT / DRY_RUN
可选:PAGES_DATA_URL(线上看板 data.json 地址,用来接续执行纪录)
可选:BOT_CANCELLED=1 — 作业取消/SIGTERM 时不要把本轮记成失败
可选:INCOMING_RUN_JSON 或 INCOMING_RUN_PATH — 长跑作业传入的最新执行纪录,与线上看板纪录合并
"""
from __future__ import annotations

from pathlib import Path

import hashlib
import json
import shutil
import os
import sys
import time

import requests

from lending.bfx import Bitfinex, SCRIPT_DIR, load_dotenv
from lending.dashboard import summary
from lending.depth_book import funding_depth_snapshot

# 本机 / Actions 产出目录(已 gitignore;由 Actions 上传为 Pages artifact,不再提交进仓库)
DASHBOARD = SCRIPT_DIR / "dashboard"
WEB_SRC = SCRIPT_DIR / "src" / "web"
DATA_PATH = DASHBOARD / "data.json"
LEGACY_ENC = DASHBOARD / "data.enc"
LOG_PATH = SCRIPT_DIR / "bot_run.log"
DEFAULT_PAGES_DATA_URL = "https://xifeng008.github.io/bitfinex-lending-bot/data.json"
MAX_RUNS = 50
MAX_LOG_CHARS = 8000



def funding_ticker_frr(client: Bitfinex, symbol: str) -> dict | None:
    """公开 ticker 的牌价 FRR 快照,供看板展示。

    GET /v2/ticker/{symbol}:第 0 项是 FRR(小数日利率),与 bot.funding_frr_daily_pct
    同口径,日利率% = FRR × 100;第 15 项是 FRR_AMOUNT_AVAILABLE(FRR 可借量)。
    失败或 FRR <= 0 时回 None,看板显示「–」,不伪造数字。
    """
    try:
        tick = client.public(f"ticker/{symbol}")
        if not isinstance(tick, list) or not tick:
            return None
        frr = abs(float(tick[0]))
        if not frr > 0:
            return None
        amount = None
        if len(tick) > 15 and tick[15] is not None:
            amount = float(tick[15])
            if amount < 0:
                amount = None
    except Exception as exc:  # noqa: BLE001 — ticker 失败不影响账户快照
        print(f"{symbol}: 取 FRR ticker 失败 — {exc}")
        return None
    daily_pct = frr * 100
    return {
        "daily_pct": daily_pct,
        "apr_pct": daily_pct * 365,
        "amount_available": amount,
        "fetched_ms": int(time.time() * 1000),
    }


def sync_pages_assets() -> None:
    """把 src/web 前端源复制到 dashboard/(Pages 输出)。只同步静态页,绝不改 data.json。"""
    if not WEB_SRC.is_dir():
        return
    DASHBOARD.mkdir(exist_ok=True)
    for src in WEB_SRC.rglob("*"):
        if not src.is_file() or src.name == "data.json":
            continue
        dest = DASHBOARD / src.relative_to(WEB_SRC)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
    # GitHub Pages 的静态资源会被浏览器缓存 10 分钟;内容变化时换新 URL,
    # 避免新 HTML 搭配浏览器里的旧 CSS / JS。
    index = DASHBOARD / "index.html"
    if index.is_file():
        html = index.read_text(encoding="utf-8")
        for asset in ("css/app.css", "js/app.js"):
            path = DASHBOARD / asset
            if path.is_file():
                version = hashlib.sha256(path.read_bytes()).hexdigest()[:12]
                html = html.replace(f'"{asset}"', f'"{asset}?v={version}"')
        index.write_text(html, encoding="utf-8")


def live_slot_name(ms: int) -> str:
    """UTC 分钟槽位名,例如 202612070954。"""
    return time.strftime("%Y%m%d%H%M", time.gmtime(ms / 1000.0))


def live_slot_names(ms: int, *, ahead: int = 3, behind: int = 0) -> list[str]:
    """当前分钟及前后若干分钟的槽位名(UTC)。ahead 用于预写未来分钟,避免 404 被 CDN 缓存。"""
    minute = 60_000
    base = (int(ms) // minute) * minute
    return [live_slot_name(base + i * minute) for i in range(-behind, ahead + 1)]


def pages_base_url() -> str:
    url = os.environ.get("PAGES_DATA_URL", DEFAULT_PAGES_DATA_URL).strip()
    if not url:
        return ""
    if url.endswith("/data.json"):
        return url[: -len("/data.json")]
    return url.rsplit("/", 1)[0] if "/" in url else ""


def merge_runs(*run_lists: list, limit: int = MAX_RUNS) -> list[dict]:
    """按 ts_ms 合并执行纪录,同一时间戳保留 log 更完整的一笔,新到旧排列。"""
    by_ts: dict[int, dict] = {}
    for runs in run_lists:
        for run in runs or []:
            if not isinstance(run, dict):
                continue
            ts = run.get("ts_ms")
            if ts is None:
                continue
            try:
                key = int(ts)
            except (TypeError, ValueError):
                continue
            prev = by_ts.get(key)
            if prev is None or len(str(run.get("log") or "")) > len(str(prev.get("log") or "")):
                by_ts[key] = dict(run)
    return sorted(by_ts.values(), key=lambda r: int(r.get("ts_ms") or 0), reverse=True)[:limit]


def combine_payloads(*payloads: dict) -> dict:
    """采用 generated_ms 最新的快照,执行纪录取各来源的并集。"""
    valid = [p for p in payloads if p]
    if not valid:
        return {}
    newest = max(valid, key=lambda p: int(p.get("generated_ms") or 0))
    out = dict(newest)
    out["runs"] = merge_runs(*(p.get("runs") or [] for p in valid))
    return out


def fetch_json(url: str, timeout: int = 20) -> dict | None:
    """抓 JSON。带 cache-bust 查询串;GitHub Pages CDN 可能忽略查询串,调用方应再试 live/ 槽位。"""
    try:
        resp = requests.get(
            url,
            timeout=timeout,
            headers={"Cache-Control": "no-cache", "Pragma": "no-cache"},
            params={"t": int(time.time() * 1000)},
        )
        if not resp.ok:
            if resp.status_code != 404:
                print(f"抓取 {url} HTTP {resp.status_code}")
            return None
        text = (resp.text or "").lstrip()
        if not text.startswith("{") and not text.startswith("["):
            print(f"抓取 {url} 不是 JSON")
            return None
        data = resp.json()
        return data if isinstance(data, dict) else None
    except Exception as exc:  # noqa: BLE001
        print(f"抓取 {url} 失败: {exc}")
        return None


def incoming_run() -> dict | None:
    """长跑作业经 workflow_dispatch 传入的最新一笔执行纪录。"""
    raw = os.environ.get("INCOMING_RUN_JSON", "").strip()
    path = os.environ.get("INCOMING_RUN_PATH", "").strip()
    if path:
        try:
            raw = Path(path).read_text(encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            print(f"读不到传入的执行纪录: {exc}")
            return None
    if not raw:
        return None
    try:
        run = json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        print(f"传入的执行纪录不是 JSON: {exc}")
        return None
    if not isinstance(run, dict) or run.get("ts_ms") is None:
        print("传入的执行纪录缺少 ts_ms,忽略")
        return None
    return run


def load_previous_payload() -> dict:
    """读取上一版看板 payload:本地档、公开 data.json、以及按分钟分片 live/*.json 合并。

    GitHub Pages CDN 对 data.json 固定 Cache-Control: max-age=600,且忽略查询串,
    只抓 data.json 可能拿到最多 10 分钟前的执行纪录。按分钟命名的 live/ 槽位
    10 分钟内不会复用,第一次请求是缓存未命中,用来接续纪录。
    """
    payloads: list[dict] = []
    if DATA_PATH.exists():
        try:
            payloads.append(json.loads(DATA_PATH.read_text(encoding="utf-8")))
        except Exception as exc:  # noqa: BLE001 — 档案损毁就改抓线上
            print(f"读不到本地执行纪录,改从线上看板抓: {exc}")
    url = os.environ.get("PAGES_DATA_URL", DEFAULT_PAGES_DATA_URL).strip()
    if url:
        remote = fetch_json(url)
        if remote:
            payloads.append(remote)
        else:
            print("线上看板 data.json 无法使用,再试按分钟分片")
        base = pages_base_url()
        if base:
            now_ms = int(time.time() * 1000)
            for slot in live_slot_names(now_ms, ahead=0, behind=12):
                got = fetch_json(f"{base}/live/{slot}.json")
                if got:
                    payloads.append(got)
    return combine_payloads(*payloads)


def previous_runs() -> list[dict]:
    return load_previous_payload().get("runs", []) or []


def write_live_slots(payload: dict, generated_ms: int) -> list[Path]:
    """写入当前分钟及未来若干分钟的 live/ 槽位,供前端绕过 data.json 的 10 分钟缓存。"""
    live_dir = DASHBOARD / "live"
    live_dir.mkdir(parents=True, exist_ok=True)
    body = json.dumps(payload, ensure_ascii=False)
    written: list[Path] = []
    for name in live_slot_names(generated_ms, ahead=3, behind=0):
        path = live_dir / f"{name}.json"
        path.write_text(body, encoding="utf-8")
        written.append(path)
    return written


# GitHub 取消作业常见退出码:130=SIGINT, 143=SIGTERM, 137=SIGKILL
_CANCEL_EXIT_CODES = {"130", "143", "137"}
# 机器人真正失败时会写入的标记(见 bot.run_once / 启动校验)
_REAL_FAIL_MARKERS = ("失败 —", "错误: 请设定", "错误: 缺少")


def bot_run_cancelled() -> bool:
    """作业被取消或进程收到终止信号时,不应把本轮标成「最近失败」。"""
    flag = os.environ.get("BOT_CANCELLED", "").strip().lower()
    if flag in ("1", "true", "yes"):
        return True
    return os.environ.get("BOT_EXIT", "0").strip() in _CANCEL_EXIT_CODES


def scrub_cancel_false_failures(runs: list[dict]) -> list[dict]:
    """数据刷新(无新 bot_run.log)时,清掉「取消作业却写成失败」的假失败。

    真实 API/挂单失败的 log 会带「失败 —」等标记;取消长跑时往往只有正常挂单
    输出,却因非零退出码被写成 ok=false,公开站就会一直显示「最近失败」。
    """
    if not runs or runs[0].get("ok") is not False:
        return runs
    log = runs[0].get("log") or ""
    if any(m in log for m in _REAL_FAIL_MARKERS):
        return runs
    fixed = dict(runs[0])
    fixed["ok"] = True
    return [fixed, *runs[1:]]


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv(SCRIPT_DIR / ".env")

    key = os.environ.get("BFX_API_KEY", "")
    secret = os.environ.get("BFX_API_SECRET", "")
    if not key or not secret:
        print("错误: 缺少 BFX_API_KEY / BFX_API_SECRET")
        return 1

    runs = previous_runs()
    extra = incoming_run()
    if extra:
        runs = merge_runs([extra], runs)
        print(f"已合并长跑作业传入的执行纪录({extra.get('ts_ms')})")
    if LOG_PATH.exists():
        cancelled = bot_run_cancelled()
        ok = os.environ.get("BOT_EXIT", "0") == "0" or cancelled
        if cancelled and os.environ.get("BOT_EXIT", "0") != "0":
            print("检测到作业取消/终止信号,本轮不记为失败")
        runs = merge_runs([{
            "ts_ms": int(time.time() * 1000),
            "ok": ok,
            "dry_run": os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes"),
            "log": LOG_PATH.read_text(encoding="utf-8-sig", errors="replace")[-MAX_LOG_CHARS:],
        }], runs)
    else:
        # Pages 独立刷新:沿用历史,但去掉取消作业留下的假失败
        before = runs[0].get("ok") if runs else None
        runs = scrub_cancel_false_failures(runs)
        if before is False and runs and runs[0].get("ok") is True:
            print("已清除取消作业留下的假失败状态")

    config = json.loads((SCRIPT_DIR / "config.json").read_text(encoding="utf-8"))
    client = Bitfinex(key, secret)
    currencies: dict[str, dict] = {}
    for ccy, cfg in config.get("currencies", {}).items():
        if not cfg.get("enabled"):
            continue
        try:
            currencies[ccy] = summary(client, ccy)
        except Exception as exc:  # noqa: BLE001
            currencies[ccy] = {"error": str(exc)}
            continue
        # 公开牌价 FRR:由发布端抓取写进 data.json,静态页不必跨域请求 Bitfinex
        currencies[ccy]["frr"] = funding_ticker_frr(client, f"f{ccy}")

    payload = {
        "generated_ms": int(time.time() * 1000),
        "currencies": currencies,
        "runs": runs,
    }
    # 公开资金盘挂单深度(USDT / USD,按 0.001%/日 分档):失败只标记不可用,不影响其余看板
    try:
        payload["funding_depth"] = funding_depth_snapshot()
    except Exception as exc:  # noqa: BLE001
        print(f"取挂单深度失败 — {exc}")
        payload["funding_depth"] = {"bucket_pct": 0.001, "max_bucket_pct": 0.06, "currencies": {}}

    DASHBOARD.mkdir(exist_ok=True)
    sync_pages_assets()
    DATA_PATH.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    slots = write_live_slots(payload, payload["generated_ms"])
    if LEGACY_ENC.exists():  # 旧的加密档已不再使用
        LEGACY_ENC.unlink()
        print(f"已移除旧的 {LEGACY_ENC.name}")
    print(
        f"已写入 {DATA_PATH}(币别: {', '.join(currencies) or '无'},"
        f"执行纪录 {len(runs)} 笔,live 槽位 {len(slots)} 个)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
