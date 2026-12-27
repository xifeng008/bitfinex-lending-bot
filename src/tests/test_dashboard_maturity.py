
"""前端看板「仓位」到期条:7 日内 / 30 日内 / 30 日以上 / 全部,四张卡都可点击。"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from lending.bfx import SCRIPT_DIR

WEB = Path(SCRIPT_DIR) / "src" / "web"
APP_JS = WEB / "js" / "app.js"

HARNESS = r"""
const fs = require("fs");
const els = {};
function mkEl(id) {
  return new Proxy({
    id, hidden: false, innerHTML: "", textContent: "", dataset: {},
    classList: { toggle() {}, add() {}, remove() {}, contains() { return false; } },
    style: {}, _listeners: {},
    setAttribute() {}, getAttribute() { return null; },
    addEventListener(t, f) { (this._listeners[t] ||= []).push(f); },
    querySelectorAll() { return []; }, querySelector() { return null; },
    closest() { return null; }, appendChild() {}, remove() {},
  }, { get(t, k) { if (k in t) return t[k]; if (typeof k === "symbol") return undefined; return () => null; } });
}
global.document = {
  body: mkEl("body"), documentElement: mkEl("html"), visibilityState: "visible",
  getElementById(id) { return els[id] ||= mkEl(id); },
  querySelectorAll() { return []; }, querySelector() { return null; },
  addEventListener() {}, createElement(t) { return mkEl(t); },
};
const store = () => { const m = {}; return { getItem: k => (k in m ? m[k] : null), setItem: (k, v) => { m[k] = String(v); }, removeItem: k => { delete m[k]; } }; };
global.localStorage = store(); global.sessionStorage = store();
global.window = { addEventListener() {}, scrollY: 0, scrollTo() {}, matchMedia: () => ({ matches: false, addEventListener() {} }), location: { search: "", href: "http://x/" } };
global.fetch = () => new Promise(() => {});
global.requestAnimationFrame = () => 0;
const src = fs.readFileSync(process.argv[2], "utf8");
const DAY = 86400000;
const pick = x => ({
  filter: x.filter, bar: x.bar, barHidden: x.barHidden,
  active: [...x.strip.matchAll(/data-mat="([^"]+)" aria-pressed="true"/g)].map(m => m[1]),
  labels: [...x.strip.matchAll(/mat-lab">([^<]+)</g)].map(m => m[1]),
  empty: (x.table.match(/pos-empty" colspan="6">([^<]+)</) || [])[1] || null,
  counts: [...x.table.matchAll(/<td>(\d+)<\/td>\s*<td>([\d,.]+)<\/td>/g)].map(m => m[1] + ":" + m[2]),
});
const harness = `
;(function () {
  const now = Date.now();
  const mk = (d, amt) => ({ expires_ms: d == null ? null : now + d * DAY + 60000, amount: amt, rate_pct: 0.03, period: 30 });
  // 模拟用户反馈的场景:4 笔 60/120 天长单合计 3,329.07 在 30 日以上
  const items = [mk(2, 1000), mk(6, 2000), mk(20, 3000), mk(29.5, 4000), mk(59.8, 1130.18), mk(59.8, 1130.18), mk(97.9, 500), mk(97.9, 568.71), mk(null, 50)];
  const total = items.reduce((s, p) => s + p.amount, 0);
  const out = {};
  out.buckets = computeMaturityBuckets(items, total).map(b => ({ key: b.key, lab: b.lab, amt: Math.round(b.amt * 100) / 100, count: b.count }));
  const d = { lent: { total, items }, offers: [] };
  lastPosCtx = { d, unit: "UST" };
  bindStaticControls();
  const strip = document.getElementById("maturityStrip");
  const click = key => {
    const pill = { dataset: { mat: key } };
    for (const f of strip._listeners.click || []) f({ target: { closest: sel => (sel === ".mat-pill" ? pill : null) } });
  };
  const snap = () => ({
    filter: posMatFilter,
    strip: strip.innerHTML,
    bar: document.getElementById("posFilterBar").innerHTML,
    barHidden: document.getElementById("posFilterBar").hidden,
    table: document.getElementById("posTable").innerHTML,
  });
  renderPositionCard(d, "UST");
  out.initial = pick(snap());
  click("gt30"); out.gt30 = pick(snap());
  click("gt30"); out.gt30off = pick(snap());
  click("7"); out.d7 = pick(snap());
  click("30"); out.d30 = pick(snap());
  click("all"); out.all = pick(snap());
  click("all"); out.allAgain = pick(snap());
  click("gt30"); click("all"); out.gt30ThenAll = pick(snap());
  for (const f of document.getElementById("posFilterBar")._listeners.click || []) f({ target: { closest: sel => (sel === ".pos-filter-clear" ? {} : null) } });
  out.cleared = pick(snap());
  const d2 = { lent: { total: 100, items: [mk(3, 100)] }, offers: [] };
  posMatFilter = "gt30";
  renderPositionCard(d2, "UST");
  out.emptyGt30 = pick(snap());
  console.log("RESULT " + JSON.stringify(out));
  process.exit(0);
})();
`;
eval(src + harness);
"""


def test_maturity_strip_labels_static():
    js = APP_JS.read_text(encoding="utf-8")
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert "3 日内到期" not in js
    assert '{ key: "7", lab: "7 日内到期"' in js
    assert '{ key: "30", lab: "30 日内到期"' in js
    assert '{ key: "gt30", lab: "30 日以上"' in js
    assert 'id="maturityStrip"' in html
    # 三栏布局保持不变
    for label in ("总览", "仓位", "收益"):
        assert f"<span>{label}</span>" in html


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_maturity_strip_buckets_and_click_filters(tmp_path):
    harness = tmp_path / "harness.js"
    harness.write_text(HARNESS, encoding="utf-8")
    proc = subprocess.run(
        ["node", str(harness), str(APP_JS)],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    line = next(l for l in proc.stdout.splitlines() if l.startswith("RESULT "))
    out = json.loads(line[len("RESULT "):])

    assert out["buckets"] == [
        {"key": "7", "lab": "7 日内到期", "amt": 3000, "count": 2},
        {"key": "30", "lab": "30 日内到期", "amt": 10000, "count": 4},
        {"key": "gt30", "lab": "30 日以上", "amt": 3329.07, "count": 4},
    ]
    assert out["initial"]["labels"] == ["7 日内到期", "30 日内到期", "30 日以上", "全部"]
    assert out["initial"]["filter"] is None
    # 未筛选时「全部」呈已选
    assert out["initial"]["active"] == ["all"]

    gt30 = out["gt30"]
    assert gt30["filter"] == "gt30" and gt30["active"] == ["gt30"]
    assert gt30["bar"].startswith("<span>已筛选：30 日以上到期（4 笔 · 3,329.07 UST）")
    assert "清除筛选" in gt30["bar"]
    assert gt30["counts"] == ["4:3,329.07"]

    assert out["gt30off"]["filter"] is None and out["gt30off"]["barHidden"] is True
    assert out["gt30off"]["active"] == ["all"]

    d7 = out["d7"]
    assert d7["filter"] == "7" and d7["active"] == ["7"]
    assert d7["bar"].startswith("<span>已筛选：7 日内到期（2 笔 · 3,000.00 UST）")
    assert d7["counts"] == ["2:3,000.00"]

    d30 = out["d30"]
    assert d30["filter"] == "30" and d30["active"] == ["30"]
    assert d30["bar"].startswith("<span>已筛选：30 日内到期（4 笔 · 10,000.00 UST）")
    assert d30["counts"] == ["4:10,000.00"]

    assert out["cleared"]["filter"] is None and out["cleared"]["barHidden"] is True
    assert out["cleared"]["active"] == ["all"]

    # 点「全部」:显示全部在贷(含无到期时间的 1 笔),与无筛选一致
    for k in ("all", "allAgain", "gt30ThenAll"):
        a = out[k]
        assert a["filter"] is None and a["barHidden"] is True, k
        assert a["active"] == ["all"], k
        assert sorted(a["counts"]) == sorted(out["initial"]["counts"]), k
        assert a["counts"] == ["9:13,379.07"], k
    assert out["emptyGt30"]["empty"] == "暂无 30 日以上到期仓位"
