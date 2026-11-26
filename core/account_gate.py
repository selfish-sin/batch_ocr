"""账号级上传闸门：同一账号同一时刻只允许固定数量的云端任务「在飞」。

为什么需要它（2026-11-26 事故）：文档级云（MinerU）的并发被三处分别限制——
卡片 `extra.max_concurrent`、`DocumentWindow` 的块窗口、`ThreadPoolExecutor` 的
线程数。三处都只在**单个客户端实例内部**生效，而多本书并行时每本书各持一个
客户端，互不知情；任何一处配置偏大（例如默认 2），日志里就会出现「前一个任务
还没返回结果，下一个文件已经上传」。用户要的语义很简单：**一条队列，前一个
任务落盘后再发下一个**。这只能由「按账号」的全局闸门保证，不能由局部并发度保证。

用法（生命周期必须覆盖 提交 → 轮询 → 下载 全程，否则「在飞」的定义就不成立）::

    from core.account_gate import hold_account

    with hold_account("mineru", "mineru-main", capacity=1, label="190 页块"):
        batch_id = submit()
        result = poll(batch_id)
        download(result)

设计约束：
- **进程级**：同一运行的批处理进程内所有书、所有块、所有线程共用同一把闸。
  跨进程（两个批次同时跑同一账号）不在这里管，由 GUI 的批次互斥体拦。
- **可重入**：同一线程重复进入不重复占位（大块上传失败后的二分重切是嵌套调用，
  不可重入的锁会在第二步直接死锁）。
- 容量只在首次创建时生效；之后传入不同值只记一条告警，不改已有闸门——
  中途改容量会让正在等待的线程永远等不到（BoundedSemaphore 无法安全扩容）。
"""

from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from typing import Dict

logger = logging.getLogger(__name__)

# 等待超过这个时长才打「正在排队」日志：短暂争用在正常调度里很常见，
# 每 200ms 刷一行会把日志冲成噪点。
SLOW_WAIT_SEC = 3.0

_DEFAULT_CAPACITY = 1


class AccountGate:
    """单个账号的并发闸门（默认容量 1 = 严格串行）。"""

    def __init__(self, key: str, capacity: int = _DEFAULT_CAPACITY):
        self.key = str(key or "default")
        self.capacity = max(1, int(capacity or _DEFAULT_CAPACITY))
        self._sem = threading.BoundedSemaphore(self.capacity)
        self._local = threading.local()

    def __repr__(self) -> str:  # 日志/排障用
        return f"<AccountGate {self.key!r} capacity={self.capacity}>"

    @contextmanager
    def hold(self, label: str = ""):
        """占住一个在飞名额；嵌套调用（同一线程）直接放行。"""
        depth = getattr(self._local, "depth", 0)
        if depth:
            self._local.depth = depth + 1
            try:
                yield self
            finally:
                self._local.depth = depth
            return

        t0 = time.time()
        acquired = self._sem.acquire(timeout=SLOW_WAIT_SEC)
        if not acquired:
            logger.info("云端账号 %s 正在等前一个任务返回（%s）；" 
                        "同一账号严格不并发上传", self.key, label or "任务")
            self._sem.acquire()
        waited = time.time() - t0
        if waited >= SLOW_WAIT_SEC:
            logger.info("云端账号 %s 已排到（等了 %.0fs，%s）", self.key, waited,
                        label or "任务")
        self._local.depth = 1
        try:
            yield self
        finally:
            self._local.depth = 0
            self._sem.release()


_gates: Dict[str, AccountGate] = {}
_gates_lock = threading.Lock()


def get_gate(account: str, capacity: int = _DEFAULT_CAPACITY) -> AccountGate:
    """取（或创建）该账号的闸门。容量以首次创建为准。"""
    key = str(account or "default")
    with _gates_lock:
        gate = _gates.get(key)
        if gate is None:
            gate = AccountGate(key, capacity)
            _gates[key] = gate
            return gate
        want = max(1, int(capacity or _DEFAULT_CAPACITY))
        if want != gate.capacity:
            logger.warning("账号闸门 %s 已存在（容量 %d），忽略新容量 %d；"
                           "改并发需重启进程", key, gate.capacity, want)
        return gate


def hold_account(engine: str, account: str, capacity: int = _DEFAULT_CAPACITY,
                 label: str = ""):
    """便捷入口：``with hold_account("mineru", "mineru-main", 1): ...``。

    engine + account 共同作键：不同厂商（不同配额体系）互不阻塞，
    同一厂商的不同账号也互不阻塞。
    """
    key = f"{str(engine or 'cloud').strip()}:{str(account or 'default').strip()}"
    return get_gate(key, capacity).hold(label)


def reset_gates() -> None:
    """清空登记（仅测试用；运行期不允许改容量）。"""
    with _gates_lock:
        _gates.clear()
