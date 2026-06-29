"""
工具函数
"""

import time
import logging
from pathlib import Path


def setup_logging(level="INFO", log_file=None):
    """配置日志"""
    fmt = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    datefmt = "%H:%M:%S"

    handlers = [logging.StreamHandler()]
    if log_file:
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))

    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format=fmt,
        datefmt=datefmt,
        handlers=handlers,
        force=True  # 允许覆盖已有的日志配置（Python 3.8+）
    )

    # 压制第三方库的日志噪音
    for noisy in ["httpx", "httpcore", "openai", "urllib3"]:
        logging.getLogger(noisy).setLevel(logging.WARNING)


def format_time(seconds: float) -> str:
    """格式化时间"""
    if seconds < 60:
        return f"{seconds:.1f}秒"
    elif seconds < 3600:
        m = int(seconds // 60)
        s = int(seconds % 60)
        return f"{m}分{s}秒"
    else:
        h = int(seconds // 3600)
        m = int((seconds % 3600) // 60)
        return f"{h}小时{m}分"


def ensure_dir(path: str) -> Path:
    """确保目录存在"""
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    return p


class Timer:
    """简单计时器"""

    def __init__(self):
        self.start_time = None

    def start(self):
        self.start_time = time.time()
        return self

    def elapsed(self) -> float:
        if self.start_time is None:
            return 0
        return time.time() - self.start_time

    def elapsed_str(self) -> str:
        return format_time(self.elapsed())
