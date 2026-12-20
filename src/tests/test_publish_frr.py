"""看板发布:公开 ticker 的牌价 FRR 快照。"""
from lending.publish import funding_ticker_frr


class FakeClient:
    def __init__(self, tick=None, exc=None):
        self.tick = tick
        self.exc = exc
        self.calls = []

    def public(self, path):
        self.calls.append(path)
        if self.exc:
            raise self.exc
        return self.tick


def test_funding_ticker_frr_reads_frr_and_amount_available():
    tick = [0.0003065808219178082, 0.00016, 120, 1, 0.0001, 2, 1, 0, 0, 0, 1, 0.0002, 0, None, None,
            37939327.12815256, 1]
    c = FakeClient(tick)
    got = funding_ticker_frr(c, "fUST")
    assert c.calls == ["ticker/fUST"]
    assert abs(got["daily_pct"] - 0.03065808219178082) < 1e-12
    assert abs(got["apr_pct"] - 0.03065808219178082 * 365) < 1e-9
    assert got["amount_available"] == 37939327.12815256
    assert got["fetched_ms"] > 0


def test_funding_ticker_frr_without_amount_field():
    got = funding_ticker_frr(FakeClient([0.0003]), "fUST")
    assert abs(got["daily_pct"] - 0.03) < 1e-12
    assert got["amount_available"] is None


def test_funding_ticker_frr_failure_returns_none():
    assert funding_ticker_frr(FakeClient(exc=RuntimeError("boom")), "fUST") is None
    assert funding_ticker_frr(FakeClient([]), "fUST") is None
    assert funding_ticker_frr(FakeClient([0]), "fUST") is None
    assert funding_ticker_frr(FakeClient(["bad"]), "fUST") is None
