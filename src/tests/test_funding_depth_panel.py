"""看板挂单深度:公开资金盘卖盘按 0.001%/日 分档,写入 data.json 的 funding_depth。"""
from decimal import Decimal
from pathlib import Path

from lending.bfx import SCRIPT_DIR
from lending import depth_book
from lending.depth_book import (
    ask_levels,
    bucket_asks,
    bucket_start_pct,
    collect_asks,
    funding_depth_snapshot,
)

WEB = Path(SCRIPT_DIR) / "src" / "web"


def pct(p):
    """日利率% -> 盘口小数利率。"""
    return float(Decimal(str(p)) / 100)


def test_bucket_boundaries_follow_example():
    # 每档含起始,不含起始 +0.001%
    assert float(bucket_start_pct(pct(0.01))) == 0.01
    assert float(bucket_start_pct(pct(0.012))) == 0.012
    assert float(bucket_start_pct(pct(0.0199999))) == 0.019
    assert float(bucket_start_pct(pct(0.02))) == 0.02
    assert float(bucket_start_pct(pct(0.0599999))) == 0.059
    assert float(bucket_start_pct(pct(0.06))) == 0.06
    assert float(bucket_start_pct(pct(0.0609999))) == 0.06
    assert float(bucket_start_pct(pct(0.061))) == 0.061


def test_bucket_asks_sums_and_cumulative_low_to_high():
    levels = [
        (pct(0.0205), 100.0),
        (pct(0.0125), 40.0),
        (pct(0.0129), 60.0),
        (pct(0.0209), 50.0),
        (pct(0.0600), 5.0),
        (pct(0.0609), 10.0),
        (pct(0.0610), 900.0),
        (pct(0.1200), 800.0),
    ]
    rows = bucket_asks(levels)
    assert [r["rate_pct"] for r in rows] == [0.012, 0.02, 0.06]
    assert [r["amount"] for r in rows] == [100.0, 150.0, 15.0]
    assert [r["cumulative"] for r in rows] == [100.0, 250.0, 265.0]


def test_snapshot_total_excludes_offers_from_0061_percent():
    def fetch(symbol, precision):
        return _book([(pct(0.03), 100.0), (pct(0.0609), 20.0), (pct(0.061), 1000.0)])

    snap = funding_depth_snapshot(fetch)
    assert snap["max_bucket_pct"] == 0.06
    for ccy in ("UST", "USD"):
        data = snap["currencies"][ccy]
        assert data["total"] == 120.0
        assert [r["rate_pct"] for r in data["buckets"]] == [0.03, 0.06]


def test_ask_levels_keeps_only_positive_amounts():
    raw = [
        [pct(0.02), 2, 1, -500.0],  # 借入买单
        [pct(0.021), 2, 1, 300.0],
        [pct(0.022), 7, 2, 0],
        ["bad", 2, 1, 5],
        [pct(0.03)],
    ]
    assert ask_levels(raw) == [(pct(0.021), 300.0)]


def _book(asks, n_pad_to=None):
    rows = [[r, 2, 1, a] for r, a in asks]
    rows.append([pct(0.01), 2, 1, -1000.0])
    return rows


def test_collect_asks_uses_p1_when_not_truncated():
    calls = []

    def fetch(symbol, precision):
        calls.append(precision)
        return _book([(pct(0.02), 10.0), (pct(0.03), 20.0)])

    levels, used = collect_asks("fUSD", fetch)
    assert used == ["P1"]
    assert calls == ["P1"]
    assert len(levels) == 2


def test_collect_asks_extends_truncated_p1_with_higher_p2_p3_without_overlap():
    p1 = _book([(pct(0.013 + i * 0.00005), 10.0) for i in range(250)])
    p1_top = max(r for r, _ in depth_book.ask_levels(p1))
    assert len(depth_book.ask_levels(p1)) == 250
    # P2:包含与 P1 重叠的低利率档,以及更高的档;满 250 档
    p2_asks = [(pct(0.0135), 999.0), (p1_top, 999.0)]
    p2_asks += [(p1_top + pct(0.0002) + i * pct(0.0001), 7.0) for i in range(248)]
    p2 = _book(p2_asks)
    p2_top = max(r for r, _ in depth_book.ask_levels(p2))
    p3 = _book([(p2_top, 555.0), (p2_top + pct(0.0005), 555.0), (p2_top + pct(0.01), 42.0)])

    books = {"P1": p1, "P2": p2, "P3": p3}
    calls = []

    def fetch(symbol, precision):
        calls.append(precision)
        return books[precision]

    levels, used = collect_asks("fUSD", fetch)
    assert calls == ["P1", "P2", "P3"]
    assert used == ["P1", "P2", "P3"]
    amounts = [a for _, a in levels]
    assert 999.0 not in amounts  # 不重复计入 P1 已有的部分
    assert 555.0 not in amounts  # 不重复计入 P2 已有的部分
    assert amounts.count(42.0) == 1
    assert len([a for a in amounts if a == 10.0]) == 250


def test_snapshot_marks_failed_currency_unavailable_and_keeps_other():
    def fetch(symbol, precision):
        if symbol == "fUSD":
            raise RuntimeError("HTTP 403")
        return _book([(pct(0.0331), 1000.0), (pct(0.0338), 500.0)])

    snap = funding_depth_snapshot(fetch)
    assert snap["bucket_pct"] == 0.001
    assert snap["currencies"]["UST"]["ok"] is True
    assert snap["currencies"]["UST"]["buckets"][0]["rate_pct"] == 0.033
    assert snap["currencies"]["USD"]["ok"] is False
    assert "403" in snap["currencies"]["USD"]["error"]


def test_publish_writes_funding_depth(monkeypatch, tmp_path):
    from lending import publish

    src = (Path(SCRIPT_DIR) / "src" / "lending" / "publish.py").read_text(encoding="utf-8")
    assert 'payload["funding_depth"] = funding_depth_snapshot()' in src
    assert publish.funding_depth_snapshot is funding_depth_snapshot


def test_overview_has_depth_panel_under_frr_card():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = (WEB / "js" / "app.js").read_text(encoding="utf-8")
    css = (WEB / "css" / "app.css").read_text(encoding="utf-8")
    side = html.index('<div class="ov-side">')
    frr = html.index('id="frrCard"')
    assert side < frr
    assert 'id="depthCard"' not in html
    assert 'class="frr-depth" data-depth-ccy=' in (WEB / "js" / "app.js").read_text(encoding="utf-8")
    assert 'class="depth-sub"' not in html
    assert "出借挂单（卖盘）按" not in html
    assert "按 0.001%/日 分档" in js
    assert "0.004%" not in html
    assert "0.002%" not in html
    assert 'id="depthGrid"' in html
    for label in ("利率档", "挂单量", "累计"):
        assert label in js
    assert 'const DEPTH_CCYS = ["UST", "USD"]' in js
    assert "renderDepth(ccyKey);" in js
    assert ".depth-scroll" in css and "overflow-y: auto" in css
    assert "scrollbar-width: none" in css
    assert ".depth-scroll::-webkit-scrollbar { display: none;" in css
    assert ".ov-side > #frrCard" in css
    assert "position: absolute; inset: 0;" in css
    # 三个标签保持不变,不恢复策略说明框
    assert html.count('class="mod-tab') == 3
    assert "策略说明" not in html


def test_frr_card_hides_offer_idle_and_available_rows():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = (WEB / "js" / "app.js").read_text(encoding="utf-8")
    card = html[html.index('id="frrCard"'):html.index('id="depthGrid"')]
    compare = js[js.index("function renderFrrCompare("):js.index("function renderMarketCards(")]
    assert "<dt>挂单 / 闲置</dt>" not in compare
    assert "FRR 可借量" not in compare
    assert "FRR 可借量" not in card
    assert "挂单 / 闲置" not in card
    assert "frrAmount" not in html and "frrAmount" not in js
    for label in ("在贷加权", "相对 FRR", "在贷金额"):
        assert f"<dt>{label}</dt>" in compare


def test_published_assets_use_content_versions(monkeypatch, tmp_path):
    import hashlib
    from lending import publish

    out = tmp_path / "dashboard"
    monkeypatch.setattr(publish, "DASHBOARD", out)
    publish.sync_pages_assets()
    html = (out / "index.html").read_text(encoding="utf-8")
    for asset in ("css/app.css", "js/app.js"):
        version = hashlib.sha256((out / asset).read_bytes()).hexdigest()[:12]
        assert f'"{asset}?v={version}"' in html
    publish.sync_pages_assets()
    assert (out / "index.html").read_text(encoding="utf-8") == html


def test_depth_follows_currency_filter_and_starting_rate_row_is_removed():
    import json
    import shutil
    import subprocess

    import pytest

    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = (WEB / "js" / "app.js").read_text(encoding="utf-8")
    for text in (html, js):
        assert "挂单起始" not in text
        assert "深度 / FRR（封顶 0.045%）取高" not in text
    assert "renderDepth(ccyKey);" in js

    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    fn = js[js.index("function renderDepth(selected) {"):js.index("function sortArrow(key) {")]
    script = """
    const DEPTH_CCYS = ["UST", "USD"];
    const ALL_KEY = "ALL";
    const payload = {funding_depth: {currencies: {}}};
    const depthScrollPositions = {};
    const rememberDepthScroll = () => {};
    const depthTableHtml = c => c;
    const classes = () => ({remove(){}, toggle(){}});
    const els = {
      depthGrid: {hidden: true, innerHTML: "", classList: classes()},
      frrCompare: {hidden: true, innerHTML: "", querySelectorAll(){return this.hidden ? [] : this.slots || [];}},
      frrCard: {classList: classes()},
      ccy: {value: "ALL"}
    };
    const document = {getElementById: id => els[id], querySelectorAll: () => []};
    """ + fn + """
    const result = {};
    for (const c of ["ALL", "UST", "USD", "ALL"]) {
      if (c === "ALL") {
        els.frrCompare.hidden = false;
        els.frrCompare.slots = DEPTH_CCYS.map(k => ({dataset: {depthCcy: k}, innerHTML: ""}));
      }
      els.ccy.value = c;
      renderDepth(c);
      result[c] = (els.frrCompare.hidden ? [] : els.frrCompare.slots.map(s => s.innerHTML))
        .concat(els.depthGrid.hidden ? [] : [els.depthGrid.innerHTML]);
    }
    console.log(JSON.stringify(result));
    """
    out = subprocess.check_output([node, "-e", script], text=True)
    assert json.loads(out) == {"ALL": ["UST", "USD"], "UST": ["UST"], "USD": ["USD"]}
