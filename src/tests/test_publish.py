"""看板发布与公开站刷新:执行纪录合并、分钟槽位、账面指纹、派发节流。"""
from __future__ import annotations

import json

from lending.pages_sync import (
    book_fingerprint,
    reset_dispatch_state,
    should_dispatch,
    trigger_pages_dashboard,
)
from lending.publish import (
    combine_payloads,
    incoming_run,
    live_slot_name,
    live_slot_names,
    merge_runs,
    pages_base_url,
)


def test_merge_runs_unions_by_ts_and_keeps_richer_log():
    older = [
        {"ts_ms": 1000, "ok": True, "log": "a"},
        {"ts_ms": 2000, "ok": True, "log": "short"},
    ]
    newer = [
        {"ts_ms": 2000, "ok": True, "log": "a much longer log"},
        {"ts_ms": 3000, "ok": False, "log": "c"},
    ]
    merged = merge_runs(older, newer)
    assert [r["ts_ms"] for r in merged] == [3000, 2000, 1000]
    assert merged[1]["log"] == "a much longer log"
    assert merged[0]["ok"] is False


def test_merge_runs_does_not_drop_history_when_remote_is_stale():
    local = [{"ts_ms": 16_00, "ok": True, "log": "old"}]
    # 公开站后来已有 17:50 的纪录,但 CDN 仍返回 16:26 那一版
    stale_remote = [{"ts_ms": 15_00, "ok": True, "log": "older"}]
    fresh_slot = [{"ts_ms": 17_50, "ok": True, "log": "latest"}, {"ts_ms": 16_00, "ok": True, "log": "old"}]
    merged = merge_runs(stale_remote, local, fresh_slot)
    assert [r["ts_ms"] for r in merged] == [17_50, 16_00, 15_00]


def test_combine_payloads_uses_newest_snapshot_and_merged_runs():
    stale = {"generated_ms": 100, "currencies": {"UST": {"lent": {"total": 1}}}, "runs": [{"ts_ms": 1, "log": "a"}]}
    fresh = {"generated_ms": 200, "currencies": {"UST": {"lent": {"total": 9}}}, "runs": [{"ts_ms": 2, "log": "b"}]}
    out = combine_payloads(stale, fresh)
    assert out["generated_ms"] == 200
    assert out["currencies"]["UST"]["lent"]["total"] == 9
    assert [r["ts_ms"] for r in out["runs"]] == [2, 1]


def test_live_slot_names_cover_current_and_lookahead():
    # 2026-12-07 09:54:40 UTC
    ms = 1_796_637_280_000
    assert live_slot_name(ms) == "202612070954"
    assert live_slot_names(ms, ahead=3, behind=0) == [
        "202612070954", "202612070955", "202612070956", "202612070957",
    ]
    assert live_slot_names(ms, ahead=0, behind=2) == [
        "202612070952", "202612070953", "202612070954",
    ]


def test_live_slot_rolls_over_the_hour(monkeypatch):
    ms = 1_796_637_600_000  # 2026-12-07 10:00:00 UTC
    assert live_slot_names(ms, ahead=1, behind=1) == [
        "202612070959", "202612071000", "202612071001",
    ]


def test_pages_base_url(monkeypatch):
    monkeypatch.delenv("PAGES_DATA_URL", raising=False)
    assert pages_base_url() == "https://xifeng008.github.io/bitfinex-lending-bot"
    monkeypatch.setenv("PAGES_DATA_URL", "https://example.com/foo/data.json")
    assert pages_base_url() == "https://example.com/foo"


def test_incoming_run_from_json_and_path(monkeypatch, tmp_path):
    monkeypatch.delenv("INCOMING_RUN_JSON", raising=False)
    monkeypatch.delenv("INCOMING_RUN_PATH", raising=False)
    assert incoming_run() is None
    monkeypatch.setenv("INCOMING_RUN_JSON", json.dumps({"ts_ms": 42, "ok": True, "log": "hi"}))
    assert incoming_run()["ts_ms"] == 42
    path = tmp_path / "run.json"
    path.write_text(json.dumps({"ts_ms": 99, "ok": False, "log": "no"}), encoding="utf-8")
    monkeypatch.delenv("INCOMING_RUN_JSON")
    monkeypatch.setenv("INCOMING_RUN_PATH", str(path))
    assert incoming_run()["ts_ms"] == 99


def test_incoming_run_ignores_bad_payload(monkeypatch):
    monkeypatch.setenv("INCOMING_RUN_JSON", "not-json")
    monkeypatch.delenv("INCOMING_RUN_PATH", raising=False)
    assert incoming_run() is None
    monkeypatch.setenv("INCOMING_RUN_JSON", json.dumps({"ok": True}))
    assert incoming_run() is None


class FakeClient:
    def __init__(self, offers, credits, loans, wallets):
        self.offers = offers
        self.credits = credits
        self.loans = loans
        self.wallets = wallets

    def auth(self, path, body=None):
        if "offers" in path:
            return self.offers
        if "credits" in path:
            return self.credits
        if "loans" in path:
            return self.loans
        if path.endswith("wallets"):
            return self.wallets
        raise AssertionError(path)


def _offer(oid, amount, rate, period):
    row = [0] * 16
    row[0], row[4], row[14], row[15] = oid, amount, rate, period
    return row


def _loan(oid, amount, rate, period):
    row = [0] * 20
    row[0], row[5], row[11], row[12] = oid, amount, rate, period
    return row


def test_book_fingerprint_changes_when_offers_or_loans_change():
    wallets = [["funding", "UST", 100.0, 0, 1.0]]
    client = FakeClient(
        offers=[_offer(1, 1000, 0.0003, 7)],
        credits=[_loan(2, 1117, 0.00022, 120)],
        loans=[_loan(3, 4682, 0.0003, 7)],
        wallets=wallets,
    )
    a = book_fingerprint(client, ["UST"])
    client.offers = []
    client.loans = [_loan(3, 4682, 0.0003, 7), _loan(4, 4682, 0.0003, 7)]
    b = book_fingerprint(client, ["UST"])
    assert a != b
    c = book_fingerprint(client, ["UST"])
    assert b == c


def test_should_dispatch_reasons():
    assert should_dispatch(now=10, last_ts=0, min_gap=60, token="t", repo="r", enabled=False) == "disabled"
    assert should_dispatch(now=10, last_ts=0, min_gap=60, token="", repo="r", enabled=True) == "missing-token-or-repo"
    assert should_dispatch(now=50, last_ts=10, min_gap=60, token="t", repo="r", enabled=True) == "debounce"
    assert should_dispatch(now=80, last_ts=10, min_gap=60, token="t", repo="r", enabled=True) is None


class FakeProc:
    def __init__(self, code=0, stdout="[]", stderr=""):
        self.returncode = code
        self.stdout = stdout
        self.stderr = stderr


def test_trigger_pages_dashboard_skips_when_busy_and_never_starts_lend_job(monkeypatch):
    reset_dispatch_state()
    monkeypatch.setenv("TRIGGER_PAGES_ON_CHANGE", "1")
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_REPOSITORY", "xifeng008/bitfinex-lending-bot")
    seen = []

    def runner(cmd, **kwargs):
        seen.append(cmd)
        return FakeProc(0, "[]")

    assert trigger_pages_dashboard(reason="book-change", run={"ts_ms": 1, "ok": True, "log": "x"},
                                   runner=runner, now=100, open_run_check=lambda: True) is False
    assert seen == []

    reset_dispatch_state()
    assert trigger_pages_dashboard(reason="book-change", run={"ts_ms": 1, "ok": True, "log": "x"},
                                   runner=runner, now=100, open_run_check=lambda: False) is True
    assert len(seen) == 1
    cmd = seen[0]
    assert cmd[:4] == ["gh", "workflow", "run", "pages-dashboard.yml"]
    assert "lending-bot.yml" not in cmd
    assert "--ref" in cmd and "master" in cmd
    assert any(x.startswith("reason=") or x.endswith("reason=book-change") or x == "reason=book-change" for x in cmd) or any(
        part.startswith("reason=") for i, part in enumerate(cmd) if True
    )
    # -f reason=book-change
    assert "-f" in cmd and "reason=book-change" in cmd
    assert "-F" in cmd
    field = cmd[cmd.index("-F") + 1]
    assert field.startswith("run_json=@")

    # debounce: second call within the gap is skipped
    assert trigger_pages_dashboard(reason="fallback", runner=runner, now=130,
                                   open_run_check=lambda: False) is False
    assert len(seen) == 1


def _iso(ts: float) -> str:
    from datetime import UTC, datetime
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _listing_runner(open_runs, calls, cancel_ok=False):
    """模拟 gh:按 --status 返回未结束的 pages run;记录取消与派发。"""
    def runner(cmd, **kwargs):
        calls.append(cmd)
        if cmd[:3] == ["gh", "run", "list"]:
            status = cmd[cmd.index("--status") + 1]
            rows = [r for r in open_runs if r["status"] == status]
            return FakeProc(0, json.dumps(rows))
        if cmd[:3] == ["gh", "run", "cancel"] or (cmd[:2] == ["gh", "api"] and "force-cancel" in cmd[-1]):
            return FakeProc(0 if cancel_ok else 1, "", "Cannot cancel")
        return FakeProc(0, "")
    return runner


def _dispatched(calls):
    return [c for c in calls if c[:3] == ["gh", "workflow", "run"]]


def _setup_env(monkeypatch):
    reset_dispatch_state()
    monkeypatch.setenv("TRIGGER_PAGES_ON_CHANGE", "1")
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_REPOSITORY", "xifeng008/bitfinex-lending-bot")


def test_zombie_queued_pages_run_does_not_block_dispatch(monkeypatch):
    """永远 queued、取消不掉的僵尸 run 不应让看板停更数小时。"""
    _setup_env(monkeypatch)
    now = 1_000_000.0
    zombie = {"databaseId": 47899824618, "status": "queued", "createdAt": _iso(now - 3 * 3600)}
    calls = []
    runner = _listing_runner([zombie], calls, cancel_ok=False)
    assert trigger_pages_dashboard(reason="fallback", runner=runner, now=now) is True
    assert len(_dispatched(calls)) == 1
    assert _dispatched(calls)[0][3] == "pages-dashboard.yml"
    assert any(c[:3] == ["gh", "run", "cancel"] for c in calls)
    assert not any("lending-bot.yml" in c for c in calls)


def test_fresh_queued_pages_run_still_blocks_dispatch(monkeypatch):
    _setup_env(monkeypatch)
    now = 1_000_000.0
    fresh = {"databaseId": 1, "status": "queued", "createdAt": _iso(now - 60)}
    calls = []
    runner = _listing_runner([fresh], calls)
    assert trigger_pages_dashboard(reason="fallback", runner=runner, now=now) is False
    assert _dispatched(calls) == []
    assert not any(c[:3] == ["gh", "run", "cancel"] for c in calls)


def test_long_in_progress_pages_run_is_cancelled_and_redispatched(monkeypatch):
    _setup_env(monkeypatch)
    now = 1_000_000.0
    hung = {"databaseId": 2, "status": "in_progress", "createdAt": _iso(now - 20 * 60)}
    calls = []
    runner = _listing_runner([hung], calls, cancel_ok=True)
    assert trigger_pages_dashboard(reason="fallback", runner=runner, now=now) is True
    assert len(_dispatched(calls)) == 1


def test_recent_in_progress_pages_run_blocks_dispatch(monkeypatch):
    _setup_env(monkeypatch)
    now = 1_000_000.0
    running = {"databaseId": 3, "status": "in_progress", "createdAt": _iso(now - 10 * 60)}
    calls = []
    runner = _listing_runner([running], calls)
    assert trigger_pages_dashboard(reason="book-change", runner=runner, now=now) is False
    assert _dispatched(calls) == []
