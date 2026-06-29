"""
API限速器 + 并发控制
负责：控制API调用频率 + 最大并发数，最大化利用额度。

线程安全设计：
  每个 GLMOCREngine 实例有自己的 RateLimiter，通过 _shared_semaphore
  类变量实现跨实例的并发控制（多worker共享同一个信号量）。
"""

import time
import threading


class RateLimiter:
    """令牌桶限速器 + 类级别并发信号量"""

    # 类级别信号量：所有实例共享（解决多线程各建各的不共享信号量问题）
    _shared_semaphore = None
    _shared_semaphore_lock = threading.Lock()

    def __init__(self, qpm=60, max_concurrent=2):
        self._interval = 60.0 / max(qpm, 1)
        self._last_call = 0.0
        self._lock = threading.Lock()

        # 类级别共享信号量（只初始化一次）
        with RateLimiter._shared_semaphore_lock:
            if RateLimiter._shared_semaphore is None:
                RateLimiter._shared_semaphore = threading.Semaphore(max_concurrent)

    @property
    def interval(self):
        return self._interval

    def acquire(self):
        """获取并发槽位 + 频率限制（阻塞直到有空位）"""
        RateLimiter._shared_semaphore.acquire()
        with self._lock:
            now = time.time()
            elapsed = now - self._last_call
            if elapsed < self._interval:
                time.sleep(self._interval - elapsed)
            self._last_call = time.time()

    def release(self):
        """释放并发槽位"""
        RateLimiter._shared_semaphore.release()

    def wait(self):
        """兼容旧接口：只做频率限制，不管并发"""
        with self._lock:
            now = time.time()
            elapsed = now - self._last_call
            if elapsed < self._interval:
                time.sleep(self._interval - elapsed)
            self._last_call = time.time()
