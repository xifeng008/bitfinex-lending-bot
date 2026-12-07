"""公开看板同步:侦测借贷账面变化,并请求 pages-dashboard 部署。

长跑作业写的 dashboard/ 只在 runner 本地;公开站要靠 Pages Dashboard
工作流重新拉账户并部署。此模块在账面变化(或定时兜底)后触发该工作流,
不会派发放贷作业。
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from lending.bfx import (
    C_AMOUNT,
    C_ID,
    C_PERIOD,
    C_RATE,
    O_AMOUNT,
    O_ID,
    O_PERIOD,
    O_RATE,
    SCRIPT_DIR,
    W_AVAILABLE,
    W_BALANCE,
    W_CURRENCY,
    W_TYPE,
    Bitfinex,
    log,
)

PAGES_WORKFLOW = "pages-dashboard.yml"
MIN_DISPATCH_GAP_SEC = 60.0
_LAST_DISPATCH_TS = 0.0

DATA_PATH = SCRIPT_DIR / "dashboard" / "data.json"

Runner = Callable[..., subprocess.CompletedProcess]


def reset_dispatch_state() -> None:
    global _LAST_DISPATCH_TS
    _LAST_DISPATCH_TS = 0.0


def _round(n: float, digits: int = 8) -> float:
    return round(float(n or 0), digits)


def book_fingerprint(client: Bitfinex, currencies: list[str]) -> str:
    """账户挂单、未使用贷款、已使用放贷与钱包余额的稳定指纹。"""
    parts: list[dict] = []
    for ccy in currencies:
        symbol = f"f{ccy}"
        offers = _rows(
            client.auth(f"auth/r/funding/offers/{symbol}"),
            O_ID, O_AMOUNT, O_RATE, O_PERIOD
        )
        credits = _rows(
            client.auth(f"auth/r/funding/credits/{symbol}"),
            C_ID, C_AMOUNT, C_RATE, C_PERIOD
        )
        loans = _rows(
            client.auth(f"auth/r/funding/loans/{symbol}"),
            C_ID, C_AMOUNT, C_RATE, C_PERIOD
        )
        balance = available = 0.0
        for wallet in client.auth("auth/r/wallets"):
            if wallet[W_TYPE] == "funding" and wallet[W_CURRENCY] == ccy:
                balance = _round(wallet[W_BALANCE], 8)
                available = _round(wallet[W_AVAILABLE], 8)
        parts.append({
            "ccy": ccy,
            "balance": balance,
            "available": available,
            "offers": offers,
            "credits": credits,
            "loans": loans,
        })
    return json.dumps(parts, sort_keys=True, separators=(",", ":"))


def _rows(entries: list, id_i: int, amt_i: int, rate_i: int, period_i: int) -> list[list]:
    rows = []
    for entry in entries or []:
        try:
            oid = int(entry[id_i])
            amount = _round(entry[amt_i], 8)
            rate = _round(entry[rate_i], 10)
            period = int(entry[period_i] or 0)
        except (TypeError, ValueError, IndexError):
            continue
        rows.append([oid, amount, rate, period])
    rows.sort(key=lambda r: r[0])
    return rows


def latest_local_run() -> dict | None:
    if not DATA_PATH.exists():
        return None
    try:
        runs = json.loads(DATA_PATH.read_text(encoding="utf-8")).get("runs") or []
        return runs[0] if runs else None
    except Exception:  # noqa: BLE001
        return None


def _default_runner(*args, **kwargs) -> subprocess.CompletedProcess:
    kwargs.setdefault("check", False)
    kwargs.setdefault("capture_output", True)
    kwargs.setdefault("text", True)
    return subprocess.run(*args, **kwargs)


def workflow_has_open_run(repo: str, runner: Runner | None = None) -> bool:
    run = runner or _default_runner
    for status in ("in_progress", "queued"):
        proc = run(
            ["gh", "run", "list", "--repo", repo, "--workflow", PAGES_WORKFLOW,
             "--status", status, "--limit", "1", "--json", "databaseId"],
        )
        if proc.returncode != 0:
            continue
        text = (proc.stdout or "").strip()
        if text and text != "[]":
            return True
    return False


def should_dispatch(*, now: float, last_ts: float, min_gap: float,
                    token: str, repo: str, enabled: bool) -> str | None:
    """返回跳过原因,或 None 表示可以派发。"""
    if not enabled:
        return "disabled"
    if not token or not repo:
        return "missing-token-or-repo"
    if last_ts and now - last_ts < min_gap:
        return "debounce"
    return None


def trigger_pages_dashboard(
    *,
    reason: str = "",
    run: dict | None = None,
    runner: Runner | None = None,
    now: float | None = None,
    min_gap: float = MIN_DISPATCH_GAP_SEC,
    open_run_check: Callable[[], bool] | None = None,
) -> bool:
    """请求 pages-dashboard 工作流。成功派发返回 True。

    需要环境变数 TRIGGER_PAGES_ON_CHANGE=1、GITHUB_TOKEN、GITHUB_REPOSITORY。
    不会触发 lending-bot。若已有 Pages 刷新在排队或进行中,则跳过以免互相取消。
    """
    global _LAST_DISPATCH_TS
    enabled = os.environ.get("TRIGGER_PAGES_ON_CHANGE", "").strip().lower() in ("1", "true", "yes")
    token = os.environ.get("GITHUB_TOKEN", "").strip() or os.environ.get("GH_TOKEN", "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    ref = os.environ.get("PAGES_WORKFLOW_REF", "").strip() or "master"
    ts = time.time() if now is None else now
    skip = should_dispatch(
        now=ts, last_ts=_LAST_DISPATCH_TS, min_gap=min_gap,
        token=token, repo=repo, enabled=enabled,
    )
    if skip:
        if skip == "debounce":
            log(f"公开看板刷新跳过(距上次不足 {min_gap:.0f} 秒)")
        return False

    run_cmd = runner or _default_runner
    busy = open_run_check() if open_run_check is not None else workflow_has_open_run(repo, run_cmd)
    if busy:
        log("公开看板刷新已在进行或排队,本轮不重复派发")
        return False

    cmd = [
        "gh", "workflow", "run", PAGES_WORKFLOW,
        "--repo", repo,
        "--ref", ref,
        "-f", f"reason={reason or 'refresh'}",
    ]
    tmp: Path | None = None
    try:
        if run:
            handle = tempfile.NamedTemporaryFile(
                "w", suffix=".json", delete=False, encoding="utf-8",
            )
            json.dump(run, handle, ensure_ascii=False)
            handle.close()
            tmp = Path(handle.name)
            cmd.extend(["-F", f"run_json=@{tmp}"])
        env = dict(os.environ)
        env.setdefault("GH_TOKEN", token)
        env.setdefault("GITHUB_TOKEN", token)
        proc = run_cmd(cmd, env=env)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            log(f"请求刷新公开看板失败: {err}")
            return False
        _LAST_DISPATCH_TS = ts
        return True
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
