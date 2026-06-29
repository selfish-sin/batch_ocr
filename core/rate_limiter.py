"""
API限速器 + 并发控制
负责：控制API调用频率 + 最大并发数，最大化利用额度。
"""

import time
import threading


class RateLimiter:
    """QPM限速器 — 深层API调用默认qpm=120(0.5s间隔)，并发控制由主流程统一管理"""

    def __init__(self, qpm=120, max_concurrent=4):
        self._interval = 60.0 / max(qpm, 1)
        self._last_call = 0.0
        self._lock = threading.Lock()
        self._semaphore = threading.Semaphore(max_concurrent)

    @property
    def interval(self):
        return self._interval

    def acquire(self):
        """获取并发槽位 + 频率限制"""
        self._semaphore.acquire()
        with self._lock:
            now = time.time()
            elapsed = now - self._last_call
            if elapsed < self._interval:
                time.sleep(self._interval - elapsed)
            self._last_call = time.time()

    def release(self):
        """释放并发槽位"""
        self._semaphore.release()

    def wait(self):
        """兼容旧接口：只做频率限制"""
        with self._lock:
            now = time.time()
            elapsed = now - self._last_call
            if elapsed < self._interval:
                time.sleep(self._interval - elapsed)
            self._last_call = time.time()
