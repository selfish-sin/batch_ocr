"""
环境变量加载工具
负责：读取可写根目录 .env 文件，但不会把密钥写进代码。
"""

import os
from pathlib import Path

from core.runtime_paths import writable_root


def load_env(env_path=None):
    """加载 .env 到 os.environ，已存在的环境变量不覆盖。

    冻结态读 EXE 同目录的 ``.env``（用户数据），源码态仍是项目根。
    """
    if env_path is None:
        env_path = writable_root() / ".env"
    else:
        env_path = Path(env_path)

    if not env_path.exists():
        return False

    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value
    return True
