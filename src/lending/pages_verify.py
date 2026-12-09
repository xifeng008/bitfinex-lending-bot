"""Deploy 后核对公开站是否跟上这次构建的 generated_ms。

原因:actions/deploy-pages 把 GITHUB_SHA 当作 pages_build_version。同一 commit
上反复部署时,GitHub 可能报告成功但仍提供旧产物。pages_build_version 必须是
仓库里真实存在的 commit SHA(换成时间戳会 404),所以只能在确认公开站落后时
新建真实空 commit,再 workflow_dispatch pages-dashboard。

此模块只服务公开看板发布,不改动放贷策略。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from lending.publish import (
    DEFAULT_PAGES_DATA_URL,
    fetch_json,
    live_slot_names,
    pages_base_url,
)

# 本次构建比公开站新出这么多 → 判定卡住(给 CDN/传播留 6–8 分钟缓冲)
STALE_LAG_MS = 7 * 60 * 1000
# 已做过 bump 空提交后的冷却,避免连环空提交
COOLDOWN_SEC = 18 * 60
# 空提交说明(冷却判定也认这个前缀/全文)
BUMP_MESSAGE = "pages: empty commit to unblock stale GitHub Pages deploy"
BUMP_MESSAGE_PREFIXES = (
    BUMP_MESSAGE,
    "Bump commit so GitHub Pages will publish the latest dashboard",
)
PAGES_WORKFLOW = "pages-dashboard.yml"
DEFAULT_REF = "master"
# 部署刚成功时公开站可能尚未传播:先等再查,并重试几次
DEFAULT_PROPAGATION_WAITS_SEC = (45, 30, 30, 45)
# 当前分钟附近的 live 槽位(UTC),behind 覆盖 CDN 延迟
LIVE_SLOT_BEHIND = 3
LIVE_SLOT_AHEAD = 1

Runner = Callable[..., subprocess.CompletedProcess]
FetchJson = Callable[..., dict | None]


def _default_runner(*args, **kwargs) -> subprocess.CompletedProcess:
    kwargs.setdefault("check", False)
    kwargs.setdefault("capture_output", True)
    kwargs.setdefault("text", True)
    return subprocess.run(*args, **kwargs)


def parse_generated_ms(raw: str | int | float | None) -> int | None:
    if raw is None or raw == "":
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def is_public_stale(
    built_ms: int,
    public_ms: int | None,
    *,
    lag_ms: int = STALE_LAG_MS,
) -> bool:
    """公开站拿不到快照,或落后本次构建超过 lag_ms,视为卡住。"""
    if public_ms is None:
        return True
    return int(built_ms) - int(public_ms) > int(lag_ms)


def is_bump_message(message: str | None) -> bool:
    text = (message or "").strip()
    if not text:
        return False
    first = text.splitlines()[0].strip()
    return any(first == prefix or first.startswith(prefix) for prefix in BUMP_MESSAGE_PREFIXES)


def in_bump_cooldown(
    *,
    message: str | None,
    commit_ts: float | None,
    now: float,
    cooldown_sec: float = COOLDOWN_SEC,
) -> bool:
    """最新 commit 已是 bump 说明且仍在冷却期内 → 不要再空提交。"""
    if not is_bump_message(message):
        return False
    if commit_ts is None:
        return False
    return (now - float(commit_ts)) < float(cooldown_sec)


def decide_recovery(
    *,
    built_ms: int,
    public_ms: int | None,
    latest_message: str | None,
    latest_commit_ts: float | None,
    now: float,
    lag_ms: int = STALE_LAG_MS,
    cooldown_sec: float = COOLDOWN_SEC,
) -> str:
    """返回动作:ok / cooldown / recover。"""
    if not is_public_stale(built_ms, public_ms, lag_ms=lag_ms):
        return "ok"
    if in_bump_cooldown(
        message=latest_message,
        commit_ts=latest_commit_ts,
        now=now,
        cooldown_sec=cooldown_sec,
    ):
        return "cooldown"
    return "recover"


def newest_public_generated_ms(
    *,
    now_ms: int | None = None,
    base_url: str | None = None,
    fetch: FetchJson | None = None,
    behind: int = LIVE_SLOT_BEHIND,
    ahead: int = LIVE_SLOT_AHEAD,
) -> int | None:
    """读取公开 data.json 与附近 live 分钟槽,取能读到的最新 generated_ms。"""
    get = fetch or fetch_json
    base = (base_url if base_url is not None else pages_base_url()).rstrip("/")
    if not base:
        url = os.environ.get("PAGES_DATA_URL", DEFAULT_PAGES_DATA_URL).strip()
        base = url[: -len("/data.json")] if url.endswith("/data.json") else url.rsplit("/", 1)[0]
    ts = int(time.time() * 1000) if now_ms is None else int(now_ms)
    candidates: list[int] = []
    for url in [f"{base}/data.json", *(f"{base}/live/{slot}.json" for slot in live_slot_names(ts, ahead=ahead, behind=behind))]:
        payload = get(url)
        if not payload:
            continue
        ms = parse_generated_ms(payload.get("generated_ms"))
        if ms is not None:
            candidates.append(ms)
    return max(candidates) if candidates else None


def wait_for_public_generated_ms(
    *,
    built_ms: int,
    waits_sec: tuple[float, ...] | list[float] = DEFAULT_PROPAGATION_WAITS_SEC,
    sleep: Callable[[float], None] = time.sleep,
    now_ms: Callable[[], int] | None = None,
    lag_ms: int = STALE_LAG_MS,
    **kwargs: Any,
) -> tuple[int | None, bool]:
    """隔一会儿再查并重试。返回 (公开站最新 generated_ms, 是否仍判定卡住)。"""
    clock = now_ms or (lambda: int(time.time() * 1000))
    public_ms: int | None = None
    stale = True
    for delay in waits_sec:
        if delay and delay > 0:
            sleep(float(delay))
        public_ms = newest_public_generated_ms(now_ms=clock(), **kwargs)
        stale = is_public_stale(built_ms, public_ms, lag_ms=lag_ms)
        if not stale:
            return public_ms, False
    return public_ms, True


def _parse_iso_ts(value: str | None) -> float | None:
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def latest_master_commit(
    repo: str,
    *,
    ref: str = DEFAULT_REF,
    runner: Runner | None = None,
) -> dict:
    """读取 master 最新 commit 的 sha / message / 作者时间戳。"""
    run = runner or _default_runner
    proc = run([
        "gh", "api",
        f"repos/{repo}/commits/{ref}",
        "--jq", "{sha: .sha, message: .commit.message, date: .commit.author.date, tree: .commit.tree.sha}",
    ])
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"读不到 {repo}@{ref}: {err}")
    data = json.loads((proc.stdout or "").strip() or "{}")
    return {
        "sha": data.get("sha") or "",
        "message": data.get("message") or "",
        "date": data.get("date") or "",
        "tree": data.get("tree") or "",
        "ts": _parse_iso_ts(data.get("date")),
    }


def create_empty_commit(
    repo: str,
    *,
    ref: str = DEFAULT_REF,
    message: str = BUMP_MESSAGE,
    runner: Runner | None = None,
    parent: dict | None = None,
) -> str:
    """用 Git API 在 ref 上创建 tree 不变的空 commit,返回新 sha。"""
    run = runner or _default_runner
    head = parent or latest_master_commit(repo, ref=ref, runner=run)
    parent_sha = head["sha"]
    tree_sha = head["tree"]
    if not parent_sha or not tree_sha:
        raise RuntimeError(f"无法取得 {ref} 的 tree/parent")

    payload = json.dumps({
        "message": message,
        "tree": tree_sha,
        "parents": [parent_sha],
    })
    create = run(
        ["gh", "api", "-X", "POST", f"repos/{repo}/git/commits", "--input", "-"],
        input=payload,
    )
    if create.returncode != 0:
        err = (create.stderr or create.stdout or "").strip()
        raise RuntimeError(f"创建空 commit 失败: {err}")
    new_sha = json.loads(create.stdout or "{}").get("sha")
    if not new_sha:
        raise RuntimeError("创建空 commit 未返回 sha")

    update = run([
        "gh", "api",
        "-X", "PATCH",
        f"repos/{repo}/git/refs/heads/{ref}",
        "-f", f"sha={new_sha}",
        "-F", "force=false",
    ])
    if update.returncode != 0:
        err = (update.stderr or update.stdout or "").strip()
        raise RuntimeError(f"更新 {ref} 失败: {err}")
    return str(new_sha)


def dispatch_stale_recovery(
    repo: str,
    *,
    ref: str = DEFAULT_REF,
    reason: str = "stale-recovery",
    runner: Runner | None = None,
) -> bool:
    """派发 pages-dashboard.yml;不触发 lending-bot。"""
    run = runner or _default_runner
    proc = run([
        "gh", "workflow", "run", PAGES_WORKFLOW,
        "--repo", repo,
        "--ref", ref,
        "-f", f"reason={reason}",
    ])
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        print(f"派发 {PAGES_WORKFLOW} 失败: {err}")
        return False
    return True


def verify_and_recover(
    *,
    built_ms: int,
    repo: str | None = None,
    ref: str = DEFAULT_REF,
    waits_sec: tuple[float, ...] | list[float] = DEFAULT_PROPAGATION_WAITS_SEC,
    lag_ms: int = STALE_LAG_MS,
    cooldown_sec: float = COOLDOWN_SEC,
    runner: Runner | None = None,
    sleep: Callable[[float], None] = time.sleep,
    now: float | None = None,
    dry_run: bool = False,
) -> str:
    """部署成功后的入口。返回 ok / cooldown / recover / recover-failed / skipped。"""
    if built_ms <= 0:
        print("缺少本次构建 generated_ms,跳过公开站核对")
        return "skipped"

    public_ms, stale = wait_for_public_generated_ms(
        built_ms=built_ms,
        waits_sec=waits_sec,
        sleep=sleep,
        lag_ms=lag_ms,
    )
    lag_min = None if public_ms is None else (built_ms - public_ms) / 60_000.0
    if public_ms is None:
        print(f"公开站读不到 generated_ms;本次构建={built_ms}({_fmt_shanghai(built_ms)})")
    else:
        print(
            f"公开站最新 generated_ms={public_ms}({_fmt_shanghai(public_ms)}),"
            f"本次构建={built_ms}({_fmt_shanghai(built_ms)}),"
            f"落后 {lag_min:.1f} 分钟"
        )

    if not stale:
        print("核对:公开站已跟上本次构建,无需空提交")
        return "ok"

    repository = (repo or os.environ.get("GITHUB_REPOSITORY", "")).strip()
    if not repository:
        print("缺少 GITHUB_REPOSITORY,无法恢复")
        return "recover-failed"

    run = runner or _default_runner
    head = latest_master_commit(repository, ref=ref, runner=run)
    ts = time.time() if now is None else now
    action = decide_recovery(
        built_ms=built_ms,
        public_ms=public_ms,
        latest_message=head.get("message"),
        latest_commit_ts=head.get("ts"),
        now=ts,
        lag_ms=lag_ms,
        cooldown_sec=cooldown_sec,
    )
    if action == "ok":
        print("核对:公开站已跟上本次构建,无需空提交")
        return "ok"
    if action == "cooldown":
        print(
            f"核对:公开站仍落后,但最近已有 bump 空提交({head.get('sha', '')[:12]})"
            f"且在 {int(cooldown_sec / 60)} 分钟冷却期内,本轮不再空提交"
        )
        return "cooldown"

    print(
        f"核对:公开站卡住(落后超过 {int(lag_ms / 60_000)} 分钟),"
        f"准备在 {ref} 创建空提交并派发 stale-recovery"
    )
    if dry_run:
        print("dry-run:跳过空提交与派发")
        return "recover"

    try:
        new_sha = create_empty_commit(
            repository, ref=ref, message=BUMP_MESSAGE, runner=run, parent=head,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"创建空提交失败: {exc}")
        return "recover-failed"
    print(f"已创建空提交 {new_sha}")

    if not dispatch_stale_recovery(repository, ref=ref, runner=run):
        return "recover-failed"
    print(f"已派发 {PAGES_WORKFLOW} reason=stale-recovery ref={ref}")
    return "recover"


def _fmt_shanghai(ms: int) -> str:
    tz = timezone.utc
    # Asia/Shanghai = UTC+8
    from datetime import timedelta
    sh = timezone(timedelta(hours=8))
    return datetime.fromtimestamp(ms / 1000.0, sh).strftime("%Y-%m-%d %H:%M:%S CST")


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = list(sys.argv[1:] if argv is None else argv)
    dry_run = "--dry-run" in args
    built = parse_generated_ms(os.environ.get("BUILT_GENERATED_MS"))
    if built is None:
        # 也允许从本地刚写出的 dashboard/data.json 读(便于手工跑)
        path = os.environ.get("BUILT_DATA_PATH", "dashboard/data.json")
        try:
            built = parse_generated_ms(json.loads(open(path, encoding="utf-8").read()).get("generated_ms"))
        except Exception:  # noqa: BLE001
            built = None
    if built is None:
        print("错误:请设定 BUILT_GENERATED_MS 或提供 dashboard/data.json")
        return 2

    waits_env = os.environ.get("PAGES_VERIFY_WAITS_SEC", "").strip()
    if waits_env:
        waits = tuple(float(x) for x in waits_env.split(",") if x.strip())
    else:
        waits = DEFAULT_PROPAGATION_WAITS_SEC

    result = verify_and_recover(
        built_ms=built,
        waits_sec=waits,
        dry_run=dry_run,
    )
    # recover-failed 不让 deploy 作业失败到红灯连环:记录即可,下次 schedule 还会再核
    print(f"pages_verify result={result}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
