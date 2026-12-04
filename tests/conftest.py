"""pytest 引导：把仓库根目录（容器内为 /app）加入 sys.path。

这样无论用 ``python -m pytest tests/`` 还是控制台脚本 ``pytest tests/``，
测试模块里的 ``import app...`` 都能解析；在 Docker Compose 中
``./tests`` 以只读卷挂到 /app/tests，本文件同样随挂载生效。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
