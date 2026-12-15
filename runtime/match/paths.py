"""Policy Evidence 主线路径与运行目录配置。

- 代码目录：``match/paths.py`` → ``parents[0]`` = match，``parents[1]`` = 仓库根；
- 数据与 Policy Store 默认放 ``<库根>/data/``，可用环境变量 ``MATCH_DATA_ROOT`` 覆盖；
- 运行产物默认写到 ``<库根>/runs/``，可用环境变量 ``MATCH_RUN_ROOT`` 覆盖。
"""
from __future__ import annotations

import os
from pathlib import Path

MATCH_ROOT = Path(__file__).resolve().parents[1]
DATA_ROOT = Path(os.environ.get("MATCH_DATA_ROOT") or (MATCH_ROOT / "data")).expanduser()
POLICY_STORE_ROOT = DATA_ROOT / "policy-store"
RUN_ROOT = Path(os.environ.get("MATCH_RUN_ROOT") or (MATCH_ROOT / "runs"))

__all__ = [
    "DATA_ROOT",
    "MATCH_ROOT",
    "POLICY_STORE_ROOT",
    "RUN_ROOT",
]
