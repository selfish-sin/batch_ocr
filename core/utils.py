"""
工具函数
"""

import os
import re
import shutil
import tempfile
import time
import logging
from pathlib import Path


def atomic_write_text(
    path,
    content: str,
    *,
    encoding: str = "utf-8",
    newline: str | None = None,
    backup_path=None,
) -> Path:
    """原子写文本文件：同目录临时文件 + flush + fsync + os.replace。

    防止进程崩溃、强杀或与子进程并发读写时将 .env / model_cards.json 等关键
    文件截断成 0 字节或半截 JSON。传入 ``backup_path`` 且目标文件已存在时，
    替换前先写入单份滚动备份。
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if backup_path is not None and target.exists():
        bak = Path(backup_path)
        bak.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(target, bak)
        except OSError as exc:
            logging.getLogger(__name__).warning("原子写前置备份失败 %s → %s: %s", target, bak, exc)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline=newline) as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        try:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def page_hint(pages, head=5) -> str:
    """页码清单 → 短提示（1-3、7、10-12、…共 88 页），避免几百页刷屏。

    连续页码算「一段」不按页数截断——800 页连成一段要显示 1-800，
    按页数截断反而把「缺了 1~800 页」这种最坏情况显示成「缺 1~5 页」。
    两侧共用（GUI 失败原因展示 / main.py 部分失败上报），口径必须一致。
    """
    pages = sorted(set(int(p) for p in pages or []))
    if not pages:
        return ""
    runs, start, prev = [], pages[0], pages[0]
    for p in pages[1:]:
        if p == prev + 1:
            prev = p
            continue
        runs.append((start, prev))
        start = prev = p
    runs.append((start, prev))
    text = "、".join(str(a) if a == b else f"{a}-{b}" for a, b in runs[:head])
    if len(runs) > head:
        text += f"…共 {len(pages)} 页"
    return text


def setup_logging(level="INFO", log_file=None):
    """配置日志"""
    fmt = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    # 必须带日期：batch_ocr.log 跨月/跨年追加，纯时分秒无法区分「08-27 旧事故」
    # 与「今天刚发生」，已实际误导过事故排查（09-05 MinerU 被误判不可用）
    datefmt = "%Y-%m-%d %H:%M:%S"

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
