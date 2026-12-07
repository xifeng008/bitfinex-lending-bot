#!/usr/bin/env python3
"""GitHub Actions / 兼容入口:委托给 lending.bot。

本机推荐在仓库根目录执行:
    PYTHONPATH=src python -m lending.bot

这个文件留在根目录,是因为 Actions 工作流目前调用 `python bot.py`;
改工作流文件需要 GitHub 的 workflow 权限,所以继续保留这个薄包装。
"""
from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from lending.bot import main

if __name__ == "__main__":
    sys.exit(main())
