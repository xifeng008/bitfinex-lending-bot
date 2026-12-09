"""公开站部署后核对、冷却与是否派发 stale-recovery。"""
from __future__ import annotations

import json

from lending.pages_verify import (
    BUMP_MESSAGE,
    COOLDOWN_SEC,
    STALE_LAG_MS,
    create_empty_commit,
    decide_recovery,
    dispatch_stale_recovery,
    in_bump_cooldown,
    is_bump_message,
    is_public_stale,
    newest_public_generated_ms,
    parse_generated_ms,
    verify_and_recover,
    wait_for_public_generated_ms,
)


def test_parse_generated_ms():
    assert parse_generated_ms("1796774767710") == 1796774767710
    assert parse_generated_ms(0) is None
    assert parse_generated_ms("") is None
    assert parse_generated_ms(None) is None
    assert parse_generated_ms("nope") is None


def test_is_public_stale_threshold_about_seven_minutes():
    built = 1_000_000
    # 刚好 7 分钟:不算卡住
    assert is_public_stale(built, built - STALE_LAG_MS) is False
    # 超过 7 分钟:卡住
    assert is_public_stale(built, built - STALE_LAG_MS - 1) is True
    # 公开站更新或更新:不算卡住
    assert is_public_stale(built, built) is False
    assert is_public_stale(built, built + 60_000) is False
    # 读不到公开站:当作卡住
    assert is_public_stale(built, None) is True


def test_bump_message_and_cooldown():
    assert is_bump_message(BUMP_MESSAGE) is True
    assert is_bump_message(BUMP_MESSAGE + "\n\nbody") is True
    assert is_bump_message("Bump commit so GitHub Pages will publish the latest dashboard") is True
    assert is_bump_message("Set 9% APR yield floor") is False
    now = 1_000_000.0
    assert in_bump_cooldown(
        message=BUMP_MESSAGE, commit_ts=now - (COOLDOWN_SEC - 1), now=now,
    ) is True
    assert in_bump_cooldown(
        message=BUMP_MESSAGE, commit_ts=now - (COOLDOWN_SEC + 1), now=now,
    ) is False
    assert in_bump_cooldown(
        message="other", commit_ts=now - 10, now=now,
    ) is False


def test_decide_recovery_ok_cooldown_recover():
    built = 10_000_000
    public = built - STALE_LAG_MS - 5_000
    now = 2_000.0
    assert decide_recovery(
        built_ms=built, public_ms=built - 60_000,
        latest_message="x", latest_commit_ts=now, now=now,
    ) == "ok"
    assert decide_recovery(
        built_ms=built, public_ms=public,
        latest_message=BUMP_MESSAGE, latest_commit_ts=now - 60, now=now,
    ) == "cooldown"
    assert decide_recovery(
        built_ms=built, public_ms=public,
        latest_message="feat: something else", latest_commit_ts=now - 60, now=now,
    ) == "recover"
    # 冷却已过 → 可再 recover
    assert decide_recovery(
        built_ms=built, public_ms=public,
        latest_message=BUMP_MESSAGE, latest_commit_ts=now - (COOLDOWN_SEC + 10), now=now,
    ) == "recover"


def test_newest_public_generated_ms_picks_max_across_slots():
    payloads = {
        "https://xifeng008.github.io/bitfinex-lending-bot/data.json": {"generated_ms": 100},
        "https://xifeng008.github.io/bitfinex-lending-bot/live/202612070954.json": {"generated_ms": 300},
        "https://xifeng008.github.io/bitfinex-lending-bot/live/202612070953.json": {"generated_ms": 200},
    }

    def fetch(url, timeout=20):
        # fetch_json 会带 query;这里只看 path 前缀
        base = url.split("?", 1)[0]
        return payloads.get(base)

    # 2026-12-07 09:54:40 UTC
    ms = newest_public_generated_ms(
        now_ms=1_796_637_280_000,
        base_url="https://xifeng008.github.io/bitfinex-lending-bot",
        fetch=fetch,
        behind=1,
        ahead=0,
    )
    assert ms == 300


def test_wait_retries_then_reports_fresh(monkeypatch):
    sleeps = []
    calls = {"n": 0}

    def sleep(sec):
        sleeps.append(sec)

    def fetch(url, timeout=20):
        calls["n"] += 1
        # 第二次探测才追上
        if calls["n"] >= 4:  # data.json + live slots on second round roughly
            return {"generated_ms": 1_000_000}
        return {"generated_ms": 1_000_000 - 20 * 60_000}

    public_ms, stale = wait_for_public_generated_ms(
        built_ms=1_000_000,
        waits_sec=(1, 2),
        sleep=sleep,
        now_ms=lambda: 1_796_637_280_000,
        fetch=fetch,
        base_url="https://example.com/bot",
        behind=0,
        ahead=0,
        lag_ms=STALE_LAG_MS,
    )
    assert sleeps == [1, 2]
    assert stale is False
    assert public_ms == 1_000_000


class FakeProc:
    def __init__(self, code=0, stdout="", stderr=""):
        self.returncode = code
        self.stdout = stdout
        self.stderr = stderr


def test_create_empty_commit_keeps_tree_and_updates_ref():
    calls = []

    def runner(cmd, **kwargs):
        calls.append((cmd, kwargs.get("input")))
        joined = " ".join(cmd)
        if "git/commits" in joined and "-X" in cmd and cmd[cmd.index("-X") + 1] == "POST":
            return FakeProc(0, json.dumps({"sha": "newdeadbeef"}))
        if "git/refs/heads/master" in joined and "-X" in cmd and cmd[cmd.index("-X") + 1] == "PATCH":
            return FakeProc(0, json.dumps({"ref": "refs/heads/master"}))
        raise AssertionError(cmd)

    sha = create_empty_commit(
        "xifeng008/bitfinex-lending-bot",
        runner=runner,
        parent={"sha": "oldsha", "tree": "treesha", "message": "x", "ts": 1.0},
    )
    assert sha == "newdeadbeef"
    post_cmd, post_body = calls[0]
    assert any(x.endswith("/git/commits") for x in post_cmd)
    body = json.loads(post_body)
    assert body["tree"] == "treesha"
    assert body["parents"] == ["oldsha"]
    assert body["message"] == BUMP_MESSAGE
    patch_cmd, _ = calls[1]
    assert any("git/refs/heads/master" in x for x in patch_cmd)
    assert "sha=newdeadbeef" in patch_cmd


def test_dispatch_stale_recovery_only_pages_workflow():
    calls = []

    def runner(cmd, **kwargs):
        calls.append(cmd)
        return FakeProc(0)

    assert dispatch_stale_recovery("xifeng008/bitfinex-lending-bot", runner=runner) is True
    assert calls[0][:4] == ["gh", "workflow", "run", "pages-dashboard.yml"]
    assert "lending-bot.yml" not in calls[0]
    assert "--ref" in calls[0] and "master" in calls[0]
    assert "reason=stale-recovery" in calls[0]



def test_verify_and_recover_ok_when_fresh(monkeypatch):
    monkeypatch.setattr(
        "lending.pages_verify.wait_for_public_generated_ms",
        lambda **kwargs: (kwargs["built_ms"] - 60_000, False),
    )
    called = []

    def runner(*a, **k):
        called.append(a)
        return FakeProc(1, "", "no")

    assert verify_and_recover(
        built_ms=9_000_000,
        repo="xifeng008/bitfinex-lending-bot",
        waits_sec=(0,),
        runner=runner,
        sleep=lambda s: None,
    ) == "ok"
    assert called == []


def test_verify_and_recover_cooldown_no_dispatch(monkeypatch):
    monkeypatch.setattr(
        "lending.pages_verify.wait_for_public_generated_ms",
        lambda **kwargs: (kwargs["built_ms"] - 20 * 60_000, True),
    )
    monkeypatch.setattr(
        "lending.pages_verify.latest_master_commit",
        lambda *a, **k: {
            "sha": "abc",
            "tree": "t",
            "message": BUMP_MESSAGE,
            "ts": 1_000.0,
            "date": "2026-12-09T00:00:00Z",
        },
    )
    calls = []

    def runner(cmd, **kwargs):
        calls.append(cmd)
        return FakeProc(0, "{}")

    assert verify_and_recover(
        built_ms=9_000_000,
        repo="xifeng008/bitfinex-lending-bot",
        waits_sec=(0,),
        runner=runner,
        sleep=lambda s: None,
        now=1_000.0 + 60,
    ) == "cooldown"
    assert calls == []


def test_verify_and_recover_dispatches_when_stale(monkeypatch):
    monkeypatch.setattr(
        "lending.pages_verify.wait_for_public_generated_ms",
        lambda **kwargs: (kwargs["built_ms"] - 20 * 60_000, True),
    )
    monkeypatch.setattr(
        "lending.pages_verify.latest_master_commit",
        lambda *a, **k: {
            "sha": "old",
            "tree": "tree1",
            "message": "feat: unrelated",
            "ts": 100.0,
            "date": "2026-12-08T00:00:00Z",
        },
    )
    calls = []

    def runner(cmd, **kwargs):
        calls.append(cmd)
        joined = " ".join(cmd)
        if "git/commits" in joined and "-X" in cmd and cmd[cmd.index("-X") + 1] == "POST":
            return FakeProc(0, json.dumps({"sha": "newsha"}))
        return FakeProc(0, "{}")

    assert verify_and_recover(
        built_ms=9_000_000,
        repo="xifeng008/bitfinex-lending-bot",
        waits_sec=(0,),
        runner=runner,
        sleep=lambda s: None,
        now=10_000.0,
    ) == "recover"
    assert any(c[:4] == ["gh", "workflow", "run", "pages-dashboard.yml"] for c in calls)
    assert any("reason=stale-recovery" in c for c in calls)
    assert not any("lending-bot.yml" in c for c in calls)
