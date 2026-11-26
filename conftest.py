"""Pytest 启动垫片：把项目根目录加入 sys.path。

保证无论用 ``python -m pytest``、控制台 ``pytest`` 还是从其他目录指定
``/path/to/tests``，测试里的 ``import app.main`` 都能成功。
"""

import os
import sys

_ROOT = os.path.dirname(os.path.abspath(__file__))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
