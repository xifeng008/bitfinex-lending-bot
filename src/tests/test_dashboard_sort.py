"""前端看板「仓位」表头排序:日利率 / 年化 / 实际 / 金额 / 剩余到期 / 占比 均可点击排序,笔数不可。"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from lending.bfx import SCRIPT_DIR
from tests.test_dashboard_maturity import HARNESS

WEB = Path(SCRIPT_DIR) / "src" / "web"
APP_JS = WEB / "js" / "app.js"

SORT_HARNESS = r"""
;(function () {
  const now = Date.now();
  const mk = (d, amt, rate) => ({ expires_ms: now + d * DAY + 60000, amount: amt, rate_pct: rate, period: 30 });
  const items = [mk(5, 1000, 0.05), mk(40, 4000, 0.03), mk(20, 2000, 0.04), mk(28, 500, 0.035)];
  const total = items.reduce((s, p) => s + p.amount, 0);
  const d = { lent: { total, items }, offers: [] };
  lastPosCtx = { d, unit: "UST" };
  bindStaticControls();
  const table = document.getElementById("posTable");
  const clickSort = key => {
    const btn = { dataset: { sort: key } };
    for (const f of table._listeners.click || []) f({ target: { closest: sel => (sel === ".th-sort" ? btn : null) } });
  };
  const snap = () => {
    const html = table.innerHTML;
    const heads = [...html.matchAll(/<th([^>]*)>([\s\S]*?)<\/th>/g)].map(m => {
      const aria = (m[1].match(/aria-sort="([^"]+)"/) || [])[1] || null;
      const key = (m[2].match(/data-sort="([^"]+)"/) || [])[1] || null;
      const label = key ? m[2].replace(/<[^>]+>/g, "").replace(/[↕▼▲]/g, "").trim() : m[2].trim();
      const svg = (m[2].match(/<svg class="sort-ico ([a-z]+)"[^>]*>[\s\S]*?<\/svg>/) || [])[0] || "";
      const ico = svg ? {
        state: (svg.match(/sort-ico ([a-z]+)/) || [])[1],
        hidden: /aria-hidden="true"/.test(svg),
        up: /class="sort-up"/.test(svg),
        down: /class="sort-down"/.test(svg),
        size: /width="8" height="12"/.test(svg),
        text: svg.replace(/<[^>]+>/g, ""),
      } : null;
      return { aria, key, label, ico };
    });
    const rates = [...html.matchAll(/pos-rate-cell">.*?<span>([\d.]+)%<\/span>/g)].map(m => m[1]);
    return { heads, rates, sort: { ...posSort }, plainPen: /<th>笔数<\/th>/.test(html) };
  };
  const out = {};
  renderPositionCard(d, "UST");
  out.initial = snap();
  clickSort("apr"); out.apr1 = snap();
  clickSort("apr"); out.apr2 = snap();
  clickSort("share"); out.share1 = snap();
  clickSort("share"); out.share2 = snap();
  clickSort("amount"); out.amount1 = snap();
  clickSort("days"); out.days1 = snap();
  clickSort("rate"); out.rate1 = snap();
  console.log("RESULT " + JSON.stringify(out));
  process.exit(0);
})();
"""


def test_sort_headers_static():
    js = APP_JS.read_text(encoding="utf-8")
    css = (WEB / "css" / "app.css").read_text(encoding="utf-8")
    assert 'sortTh("apr", "年化 / 实际")' in js
    assert 'sortTh("share", "占比")' in js
    # 排序图标改为内联 SVG,不再使用会被 iOS 渲染成 emoji 的 ↕ / ▼ / ▲ 字符
    assert "↕" not in js and 'sort-ico">' not in js
    assert 'aria-hidden="true"' in js and 'class="sort-up"' in js and 'class="sort-down"' in js
    assert ".th-sort .sort-ico.asc .sort-up" in css and ".th-sort .sort-ico.desc .sort-down" in css
    assert "fill: var(--mint-bright)" in css.split(".th-sort .sort-ico path")[1].split(".pos-table td")[0]
    assert "<th>笔数</th>" in js
    assert "grid-template-columns: repeat(4, minmax(0, 1fr))" in css


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_sort_headers_click(tmp_path):
    prefix = HARNESS.split("eval(src + harness);")[0]
    harness = tmp_path / "sort_harness.js"
    harness.write_text(prefix + "\neval(src + " + json.dumps(SORT_HARNESS) + ");\n", encoding="utf-8")
    proc = subprocess.run(["node", str(harness), str(APP_JS)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    line = next(l for l in proc.stdout.splitlines() if l.startswith("RESULT "))
    out = json.loads(line[len("RESULT "):])

    init = out["initial"]
    assert [h["key"] for h in init["heads"]] == ["rate", "apr", None, "amount", "days", "share"]
    assert [h["label"] for h in init["heads"] if h["key"]] == ["日利率", "年化 / 实际", "金额", "剩余到期", "占比"]
    assert init["plainPen"] is True
    # 每个可排序表头都带箭头
    assert all(h["ico"] for h in init["heads"] if h["key"])
    for h in init["heads"]:
        if h["key"]:
            assert h["ico"]["hidden"] and h["ico"]["up"] and h["ico"]["down"]
            # 默认按日利率降序,其余可排序列为未排序(双三角灰色)
            assert h["ico"]["state"] == ("desc" if h["key"] == "rate" else "none")
            assert h["ico"]["size"] and h["ico"]["text"] == ""
        else:
            assert h["ico"] is None
    assert init["rates"] == ["0.0500", "0.0400", "0.0350", "0.0300"]

    # 年化 / 实际:按日利率×365,与日利率同序;首次点击降序,再点升序
    assert out["apr1"]["sort"] == {"key": "apr", "dir": "desc"}
    assert out["apr1"]["rates"] == ["0.0500", "0.0400", "0.0350", "0.0300"]
    apr_head = next(h for h in out["apr1"]["heads"] if h["key"] == "apr")
    assert apr_head["aria"] == "descending" and apr_head["ico"]["state"] == "desc"
    assert all(h["ico"]["state"] == "none" for h in out["apr1"]["heads"] if h["key"] and h["key"] != "apr")
    assert out["apr2"]["sort"] == {"key": "apr", "dir": "asc"}
    assert out["apr2"]["rates"] == ["0.0300", "0.0350", "0.0400", "0.0500"]
    apr_head2 = next(h for h in out["apr2"]["heads"] if h["key"] == "apr")
    assert apr_head2["aria"] == "ascending" and apr_head2["ico"]["state"] == "asc"

    # 占比:与金额同序(金额 4000 / 2000 / 1000 / 500)
    assert out["share1"]["sort"] == {"key": "share", "dir": "desc"}
    assert out["share1"]["rates"] == ["0.0300", "0.0400", "0.0500", "0.0350"]
    assert out["share2"]["sort"] == {"key": "share", "dir": "asc"}
    assert out["share2"]["rates"] == ["0.0350", "0.0500", "0.0400", "0.0300"]
    assert out["amount1"]["rates"] == out["share1"]["rates"]

    # 剩余到期首次升序:5 / 20 / 28 / 40 天
    assert out["days1"]["sort"] == {"key": "days", "dir": "asc"}
    assert out["days1"]["rates"] == ["0.0500", "0.0400", "0.0350", "0.0300"]
    assert out["rate1"]["sort"] == {"key": "rate", "dir": "desc"}
