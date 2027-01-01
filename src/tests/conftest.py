"""保证可 import src/ 下的 lending 包。测试位于 src/tests/。"""


def assert_scattered(rates, center, tol=1e-6):
    """各笔利率都在 [center, center+0.001] 内,且不只落在旧的 R-0.001 下沿。"""
    assert rates, "没有挂单"
    lo = float(center)
    hi = lo + 0.001
    for r in rates:
        assert lo - tol <= float(r) <= hi + tol, (r, lo, hi)
