"""前端看板:多币种时提供「全部 (USDT+USD)」合并视图。"""
from pathlib import Path

from lending.bfx import SCRIPT_DIR

WEB = Path(SCRIPT_DIR) / "src" / "web"


def test_all_option_and_combined_view_present():
    js = (WEB / "js" / "app.js").read_text(encoding="utf-8")
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert 'const ALL_KEY = "ALL"' in js
    assert "全部 (" in js and "usable.map(displayCcy)" in js
    assert "usable.length >= 2" in js
    assert "function combineCurrencies" in js
    assert 'id="heroSplit"' in html
    assert 'id="frrCompare"' in html
