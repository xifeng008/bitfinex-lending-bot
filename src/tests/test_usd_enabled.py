"""USD 放贷启用:配置与 UST 一致,发布端同时写出 UST 与 USD(含各自 FRR)。"""
import json
from pathlib import Path

from lending import publish
from lending.bfx import SCRIPT_DIR

CONFIG = Path(SCRIPT_DIR) / "config.json"


def _config():
    return json.loads(CONFIG.read_text(encoding="utf-8"))


def test_usd_and_ust_both_enabled():
    cur = _config()["currencies"]
    assert cur["UST"]["enabled"] is True
    assert cur["USD"]["enabled"] is True


def test_usd_and_ust_independent_configs_with_new_strategy():
    cur = _config()["currencies"]
    usd, ust = cur["USD"], cur["UST"]
    # 两套独立配置:除深度门槛与模式 A 金额门槛外初期参数相同
    assert usd["ask_depth_target"] == 250000
    assert ust["ask_depth_target"] == 250000
    per_ccy = {"ask_depth_target", "wall_base_amount", "wall_confirm_amount"}
    assert {k: v for k, v in usd.items() if k not in per_ccy} == \
        {k: v for k, v in ust.items() if k not in per_ccy}
    for c in (usd, ust):
        assert c["enabled"] is True
        assert c["reserve_amount"] == 0
        assert c["max_lend_amount"] == 0
        assert c["rate_step_pct"] == 0.0008
        assert c["rate_step_minutes"] == 30
        assert c["frr_cap_pct"] == 0.045
        assert c["min_daily_rate_pct"] == 0.026
        assert c["absolute_min_daily_rate_pct"] == 0.022
        assert c["floor_hold_minutes"] == 180
        assert c["max_period_days"] == 120
        assert c["unused_recall_spread_pct"] == 0.002
        assert c["max_offer_size"] == 1500
        assert c["min_offer_size"] == 150
        assert c["num_ladder_steps"] == 1
        assert c["consolidate_dust"] is True
        assert c["min_dust_consolidate_size"] == 5.0


def test_publish_includes_enabled_usd_and_ust_with_frr(monkeypatch, tmp_path):
    monkeypatch.setenv("BFX_API_KEY", "k")
    monkeypatch.setenv("BFX_API_SECRET", "s")
    monkeypatch.setattr(publish, "Bitfinex", lambda key, secret: object())
    monkeypatch.setattr(publish, "previous_runs", lambda: [])
    monkeypatch.setattr(publish, "incoming_run", lambda: None)
    monkeypatch.setattr(publish, "LOG_PATH", tmp_path / "missing.log")
    monkeypatch.setattr(publish, "DASHBOARD", tmp_path / "dashboard")
    monkeypatch.setattr(publish, "DATA_PATH", tmp_path / "dashboard" / "data.json")
    monkeypatch.setattr(publish, "LEGACY_ENC", tmp_path / "dashboard" / "data.enc")
    monkeypatch.setattr(publish, "sync_pages_assets", lambda: None)
    monkeypatch.setattr(publish, "write_live_slots", lambda payload, ms: [])
    seen = []

    def fake_summary(client, ccy):
        seen.append(ccy)
        return {"currency": ccy, "balance": 1.0, "available": 0.0,
                "lent": {"total": 1.0, "weighted_rate_pct": 0.03, "apr_pct": 10.95, "items": []},
                "offers": [], "earnings": {"daily": []}}

    frr_calls = []

    def fake_frr(client, symbol):
        frr_calls.append(symbol)
        return {"daily_pct": 0.03, "apr_pct": 10.95, "amount_available": None, "fetched_ms": 1}

    monkeypatch.setattr(publish, "summary", fake_summary)
    monkeypatch.setattr(publish, "funding_ticker_frr", fake_frr)
    assert publish.main() == 0
    data = json.loads((tmp_path / "dashboard" / "data.json").read_text(encoding="utf-8"))
    assert set(data["currencies"]) == {"UST", "USD"}
    assert set(frr_calls) == {"fUST", "fUSD"}
    assert data["currencies"]["USD"]["frr"]["daily_pct"] == 0.03
