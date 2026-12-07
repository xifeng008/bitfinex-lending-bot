#!/usr/bin/env python3
"""本机看板的兼容入口:委托给 lending.dashboard。

本机推荐在仓库根目录执行:
    PYTHONPATH=src python -m lending.dashboard
"""
from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from lending.dashboard import main

if __name__ == "__main__":
    raise SystemExit(main())
