"""仓位剩余到期:不足 24 小时精确到分钟,满 24 小时精确到小时。"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from lending.bfx import SCRIPT_DIR
from tests.test_dashboard_maturity import HARNESS

APP_JS = Path(SCRIPT_DIR) / "src" / "web" / "js" / "app.js"

DAY = 86400000
MIN = 60000
HOUR = 3600000

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def run_js(tmp_path, body):
    prefix = HARNESS.split("eval(src + harness);")[0]
    code = ";(function () {\n" + body + "\n})();"
    harness = tmp_path / "format_harness.js"
    harness.write_text(prefix + "\neval(src + " + json.dumps(code) + ");\n", encoding="utf-8")
    proc = subprocess.run(
        ["node", str(harness), str(APP_JS)],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    line = next(l for l in proc.stdout.splitlines() if l.startswith("RESULT "))
    return json.loads(line[len("RESULT "):])


CASES = [
    (-HOUR, "已到期"),
    (0, "已到期"),
    (1, "< 1 分钟"),
    (MIN - 1, "< 1 分钟"),
    (MIN, "1 分钟"),
    (25 * MIN, "25 分钟"),
    (HOUR - 1, "59 分钟"),
    (HOUR, "1 小时"),
    (HOUR + MIN, "1 小时 1 分钟"),
    (2 * HOUR - 1, "1 小时 59 分钟"),
    (5 * HOUR + 20 * MIN + 30000, "5 小时 20 分钟"),
    (23 * HOUR + 59 * MIN, "23 小时 59 分钟"),
    (DAY - 1, "23 小时 59 分钟"),
    (DAY, "1 天"),
    (DAY + 1, "1 天"),
    (DAY + HOUR - 1, "1 天"),
    (DAY + HOUR, "1 天 1 小时"),
    (2 * DAY + 3 * HOUR + 45 * MIN, "2 天 3 小时"),
    (2 * DAY - 1, "1 天 23 小时"),
    (2 * DAY, "2 天"),
    (120 * DAY + 23 * HOUR + 59 * MIN, "120 天 23 小时"),
]


def test_format_remaining_time(tmp_path):
    values = [ms / DAY for ms, _ in CASES]
    out = run_js(tmp_path, """
      const values = %s;
      const labels = values.map(fmtDaysLeft);
      const missing = [null, undefined, NaN, Infinity, -Infinity].map(fmtDaysLeft);
      console.log("RESULT " + JSON.stringify({ labels, missing }));
      process.exit(0);
    """ % json.dumps(values))
    assert out["labels"] == [expected for _, expected in CASES]
    assert out["missing"] == ["–"] * 5


def test_positions_render_and_refresh_countdowns_without_new_data(tmp_path):
    out = run_js(tmp_path, r"""
      let now = Date.UTC(2026, 11, 31, 0, 0, 0);
      Date.now = () => now;
      const mk = (ms, rate) => ({ expires_ms: ms == null ? null : now + ms, amount: 1000, rate_pct: rate, period: 2 });
      const items = [
        mk(86400000, 0.03),
        mk(30 * 60000, 0.02),
        mk(-60000, 0.01),
        mk(null, 0.04),
      ];
      const d = { lent: { total: 4000, items }, offers: [] };
      lastPosCtx = { d, unit: "UST" };
      groupByRate(items).forEach(g => expandedPosGroups.add(g.key));
      renderPositionCard(d, "UST");
      const html = document.getElementById("posTable").innerHTML;
      const elems = [...html.matchAll(/<(div|span) class="([^"]*)" data-pos-countdown="(\d+)">((?:[^<]|<span class="pos-time-unit">[^<]*<\/span>)*)<\/\1>/g)]
        .map(m => {
          const text = value => value.replace(/<[^>]*>/g, "").replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&amp;/g, "&");
          return {
            kind: m[1] === "div" ? "group" : "detail",
            index: m[3],
            textContent: text(m[4]),
            set innerHTML(value) { this.textContent = text(value); },
            getAttribute() { return this.index; },
          };
        });
      document.querySelectorAll = sel => sel === "#posTable [data-pos-countdown]" ? elems : [];
      const snap = kind => elems.filter(e => e.kind === kind)
        .map(e => kind === "detail" ? e.textContent.split(" · ")[1] : e.textContent).sort();
      const all = () => ({ group: snap("group"), detail: snap("detail") });
      const initial = all();
      now += 60000;
      updateFreshnessOnly();
      const later = all();
      now += 30 * 60000;
      updateFreshnessOnly();
      const expired = all();
      console.log("RESULT " + JSON.stringify({ html, initial, later, expired }));
      process.exit(0);
    """)
    for stage in ("initial", "later", "expired"):
        assert [x for x in out[stage]["group"] if x != "–"] == out[stage]["detail"]
    assert out["initial"]["group"] == sorted(["1 天", "30 分钟", "已到期", "–"])
    assert out["later"]["group"] == sorted(["23 小时 59 分钟", "29 分钟", "已到期", "–"])
    assert out["expired"]["group"] == sorted(["23 小时 29 分钟", "已到期", "已到期", "–"])
    assert 'class="sort-ico' in out["html"]
