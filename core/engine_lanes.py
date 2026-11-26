"""文档级上传窗口 / 书级暂停 / 单进程 lane 调度基元。

设计（.trellis/tasks/2026-11-26-engine-lanes-pause/design.md）：

- **账号窗口**：同一云端账号任意时刻最多 ``max_inflight`` 个文档块在飞；
  ``barrier`` 模式下按组提交、组内等齐再下一组。
- **书原子**：同账号一次只允许一本书进入 ``book()``，一本书没跑完不碰下一本。
- **暂停**：只在书边界生效（``PauseController.wait_if_paused``），
  已提交的云端块不打断、不重传。
- **出书解耦**：``OutputPool`` 让 run_output 脱离识别 lane，不占云端窗口。

本模块只依赖标准库，禁止 import main / gui（避免循环依赖）。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from concurrent.futures import (FIRST_COMPLETED, Future, ThreadPoolExecutor,
                                as_completed, wait)
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

PAUSE_SIGNAL_NAME = ".pause_signal"

# 窗口因账号不可用（或 stop_check 主动叫停）而停止提交时使用的错误类型。
STOP_UNAVAILABLE = "unavailable"


class WindowStopped(Exception):
    """窗口停止提交：剩余块以该异常占位，``error_type`` 供上层记页错误。"""

    def __init__(self, error_type: str = STOP_UNAVAILABLE, message: str = ""):
        self.error_type = (error_type or STOP_UNAVAILABLE).strip() or STOP_UNAVAILABLE
        super().__init__(message or f"窗口停止提交（{self.error_type}）")


def _error_type_of(exc: BaseException | None) -> str:
    if exc is None:
        return ""
    et = getattr(exc, "error_type", None)
    if isinstance(et, str) and et.strip():
        return et.strip()
    return ""


def ask_stop(stop_check: Optional[Callable[[], Any]]) -> Optional[str]:
    """询问账号是否仍可提交。返回停止类型；None = 可继续。

    兼容三种返回：False/None-like → ``unavailable``；字符串 → 该类型；
    True/其他 → 继续。异常一律视为可继续（窗口不替调用方做健康判定）。
    """
    if stop_check is None:
        return None
    try:
        verdict = stop_check()
    except Exception:  # noqa: BLE001 — 探针异常不阻断提交
        return None
    if verdict is None or verdict is False:
        return STOP_UNAVAILABLE
    if isinstance(verdict, str):
        return verdict.strip() or STOP_UNAVAILABLE
    return None


class DocumentWindow:
    """按账号的上传窗口：书级独占 + 块级并发上限。"""

    def __init__(self, account: str, max_inflight: int = 2,
                 mode: str = "barrier"):
        self._account = str(account or "default")
        self._max_inflight = max(1, int(max_inflight or 1))
        self._mode = (mode or "barrier").strip().lower()
        if self._mode not in ("barrier", "sliding"):
            self._mode = "barrier"
        self._book_lock = threading.Lock()

    @property
    def account(self) -> str:
        return self._account

    @property
    def max_inflight(self) -> int:
        return self._max_inflight

    @property
    def mode(self) -> str:
        return self._mode

    def __repr__(self) -> str:  # 日志/排障用
        return (f"<DocumentWindow account={self._account!r} "
                f"max_inflight={self._max_inflight} mode={self._mode}>")

    @contextmanager
    def book(self):
        """独占一本书：同账号的其他书在此阻塞。"""
        acquired = self._book_lock.acquire()
        try:
            yield self
        finally:
            if acquired:
                self._book_lock.release()

    def map(self, chunks: Iterable[Any], fn: Callable[[Any], Any], *,
            stop_check: Optional[Callable[[], Any]] = None,
            stop_types: Tuple[str, ...] = (),
            label: str = "") -> Tuple[List[Tuple[Any, Optional[BaseException]]],
                                      Optional[str]]:
        """并发执行 ``fn(chunk)``，返回 (逐块结果, 停止类型)。

        结果与 ``chunks`` 同序，元素为 ``(返回值, 异常)`` 二元组。
        ``stop_check`` 在每组/每块提交前询问；命中 ``stop_types`` 后剩余块
        不再提交，统一以 :class:`WindowStopped` 占位。
        """
        chunks = list(chunks)
        results: List[Tuple[Any, Optional[BaseException]]] = [(None, None)] * len(chunks)
        if not chunks:
            return results, None
        stop_types = tuple(t for t in (stop_types or ()) if t)
        if self._mode == "sliding":
            stopped = self._map_sliding(chunks, fn, results, stop_check,
                                        stop_types, label)
        else:
            stopped = self._map_barrier(chunks, fn, results, stop_check,
                                        stop_types, label)
        if stopped:
            for i, item in enumerate(results):
                if item[0] is None and item[1] is None:
                    results[i] = (None, WindowStopped(stopped))
        return results, stopped

    # ---------- 模式实现 ----------

    def _map_barrier(self, chunks, fn, results, stop_check, stop_types,
                     label) -> Optional[str]:
        width = max(1, min(self._max_inflight, len(chunks)))
        idx = 0
        while idx < len(chunks):
            blocked = ask_stop(stop_check)
            if blocked:
                return blocked
            group = list(range(idx, min(idx + width, len(chunks))))
            if label:
                logger.debug("[窗口] %s 提交块组 %d-%d（%s）", self._account,
                             group[0] + 1, group[-1] + 1, label)
            batch: Dict[int, Tuple[Any, Optional[BaseException]]] = {}
            if len(group) == 1:
                i = group[0]
                try:
                    batch[i] = (fn(chunks[i]), None)
                except BaseException as e:  # noqa: BLE001 — 单块失败不连坐
                    batch[i] = (None, e)
            else:
                with ThreadPoolExecutor(max_workers=len(group),
                                        thread_name_prefix="doc-window") as pool:
                    futs = {pool.submit(fn, chunks[i]): i for i in group}
                    for fut in as_completed(futs):
                        i = futs[fut]
                        try:
                            batch[i] = (fut.result(), None)
                        except BaseException as e:  # noqa: BLE001
                            batch[i] = (None, e)
            stopped = None
            for i in group:
                results[i] = batch.get(i, (None, WindowStopped(STOP_UNAVAILABLE)))
                et = _error_type_of(results[i][1])
                if et and et in stop_types and stopped is None:
                    stopped = et
            idx += len(group)
            if stopped:
                return stopped
        return None

    def _map_sliding(self, chunks, fn, results, stop_check, stop_types,
                     label) -> Optional[str]:
        width = max(1, min(self._max_inflight, len(chunks)))
        stopped: Optional[str] = None
        pending: Dict[Future, int] = {}
        next_idx = 0
        pool = ThreadPoolExecutor(max_workers=width,
                                  thread_name_prefix="doc-window")
        try:
            def _fill() -> Optional[str]:
                nonlocal next_idx
                while len(pending) < width and next_idx < len(chunks):
                    blocked = ask_stop(stop_check)
                    if blocked:
                        return blocked
                    pending[pool.submit(fn, chunks[next_idx])] = next_idx
                    next_idx += 1
                return None

            stopped = _fill()
            while pending and not stopped:
                done, _ = wait(list(pending), return_when=FIRST_COMPLETED)
                for fut in done:
                    i = pending.pop(fut)
                    try:
                        results[i] = (fut.result(), None)
                    except BaseException as e:  # noqa: BLE001
                        results[i] = (None, e)
                    et = _error_type_of(results[i][1])
                    if et and et in stop_types:
                        stopped = et
                        break
                if not stopped:
                    stopped = _fill()
            # 已提交的块照常等完（不打断在飞任务）
            for fut, i in list(pending.items()):
                try:
                    results[i] = (fut.result(), None)
                except BaseException as e:  # noqa: BLE001
                    results[i] = (None, e)
            pending.clear()
        finally:
            pool.shutdown(wait=True)
        if label and stopped:
            logger.info("[窗口] %s 停止提交剩余块（%s，%s）", self._account,
                        stopped, label)
        return stopped


class WindowRegistry:
    """进程内按账号复用窗口（同账号多卡片共享同一把书锁）。"""

    _windows: Dict[str, DocumentWindow] = {}
    _lock = threading.Lock()

    @classmethod
    def get(cls, account: str, max_inflight: int = 2,
            mode: str = "barrier") -> DocumentWindow:
        key = str(account or "default")
        with cls._lock:
            win = cls._windows.get(key)
            if win is None:
                win = DocumentWindow(key, max_inflight, mode)
                cls._windows[key] = win
            return win

    @classmethod
    def reset(cls):
        with cls._lock:
            cls._windows.clear()


def get_window(account: str, max_inflight: int = 2,
               mode: str = "barrier") -> DocumentWindow:
    return WindowRegistry.get(account, max_inflight, mode)


class PauseController:
    """书边界暂停：轮询信号文件，暂停期间零新提交。

    ``status_cb`` 签名与 main._status 一致：``status_cb(stage=..., **kw)``。
    """

    def __init__(self, signal_path: str, poll_interval: float = 0.5,
                 status_cb: Optional[Callable[..., None]] = None):
        self.signal_path = signal_path
        self.poll_interval = max(0.05, float(poll_interval or 0.5))
        self.status_cb = status_cb
        self._lock = threading.Lock()

    def requested(self) -> bool:
        try:
            return os.path.exists(self.signal_path)
        except Exception:  # noqa: BLE001 — 探测失败按未暂停
            return False

    def request(self):
        with self._lock:
            try:
                parent = os.path.dirname(os.path.abspath(self.signal_path))
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(self.signal_path, "w", encoding="utf-8") as fh:
                    fh.write(str(int(time.time())))
            except Exception as e:  # noqa: BLE001
                logger.warning("写入暂停信号失败 %s: %s", self.signal_path, e)

    def resume(self):
        with self._lock:
            self._remove()

    def clear(self):
        self.resume()

    def _remove(self):
        try:
            if os.path.exists(self.signal_path):
                os.remove(self.signal_path)
        except Exception as e:  # noqa: BLE001 — 清理失败不影响继续
            logger.warning("删除暂停信号失败 %s: %s", self.signal_path, e)

    def _status(self, stage: str, **kw):
        if self.status_cb is None:
            return
        try:
            self.status_cb(stage=stage, **kw)
        except Exception:  # noqa: BLE001 — 状态输出失败不影响暂停语义
            pass

    def wait_if_paused(self, *, file: Optional[str] = None) -> bool:
        """到书边界时调用：暂停中则阻塞，直到信号被删除。返回是否真的停过。"""
        if not self.requested():
            return False
        self._status("暂停中", file=file)
        announced = False
        while self.requested():
            if not announced:
                self._status("暂停", file=file)
                announced = True
            time.sleep(self.poll_interval)
        if announced:
            self._status("继续", file=file)
        return announced

    @staticmethod
    def clear_stale(path: str):
        """启动时清掉上一进程残留的暂停信号（与 .skip_signal 同口径）。"""
        try:
            if os.path.exists(path):
                os.remove(path)
        except Exception as e:  # noqa: BLE001
            logger.warning("清理陈旧暂停信号失败 %s: %s", path, e)


class OutputPool:
    """出书线程池：与识别 lane 解耦，不占云端上传窗口。"""

    def __init__(self, max_workers: int = 1):
        self._pool = ThreadPoolExecutor(
            max_workers=max(1, int(max_workers or 1)),
            thread_name_prefix="output-pool")

    def submit(self, fn, *args, **kwargs) -> Future:
        return self._pool.submit(fn, *args, **kwargs)

    def shutdown(self, wait: bool = True):
        self._pool.shutdown(wait=wait)


# ─── 清单：按书选模型 ───────────────────────────────────────

def norm_file_key(path: str) -> str:
    """路径规范化键：大小写/相对路径/斜杠差异都不该造成匹配失败。"""
    try:
        return os.path.normcase(os.path.abspath(os.path.expanduser(str(path))))
    except Exception:  # noqa: BLE001
        return str(path)


def read_engine_manifest(path: str) -> Tuple[Optional[str], Dict[str, str]]:
    """读取 ``--file-engines`` manifest，返回 (default, {规范化路径: card_id})。

    非法 JSON / 结构不符一律抛 ValueError（中文原因，调用方据此 exit 2）。
    """
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        raise ValueError(f"manifest 文件不存在: {path}")
    except (OSError, json.JSONDecodeError) as e:
        raise ValueError(f"manifest 读取失败（{path}）: {e}")
    if not isinstance(data, dict):
        raise ValueError("manifest 根节点必须是对象")
    version = data.get("version")
    if version not in (None, 1):
        raise ValueError(f"manifest version 不支持: {version!r}（当前只认 1）")
    files = data.get("files")
    if files is None:
        files = {}
    if not isinstance(files, dict):
        raise ValueError("manifest.files 必须是对象（路径 → 卡片 id）")
    default = data.get("default")
    if default is not None and not isinstance(default, str):
        raise ValueError("manifest.default 必须是字符串")
    mapping: Dict[str, str] = {}
    base_dir = os.path.dirname(os.path.abspath(path))
    for raw_path, card_id in files.items():
        if not isinstance(raw_path, str) or not isinstance(card_id, str):
            raise ValueError("manifest.files 的键和值都必须是字符串")
        card = card_id.strip()
        if not card:
            continue
        # 相对路径相对 manifest 所在目录解析（GUI 写绝对路径，手写清单也能用）
        full = raw_path if os.path.isabs(raw_path) else os.path.join(base_dir, raw_path)
        mapping[norm_file_key(full)] = card
    return (default.strip() if isinstance(default, str) and default.strip() else None), mapping


def resolve_card_for(path: str, manifest_map: Dict[str, str],
                     db_card: Optional[str],
                     default_card: Optional[str]) -> Optional[str]:
    """优先级：manifest > files.ocr_card > 批次默认。"""
    hit = (manifest_map or {}).get(norm_file_key(path))
    if hit:
        return hit
    db_value = (db_card or "").strip()
    if db_value:
        return db_value
    default = (default_card or "").strip()
    return default or None


def group_files_by_card(items: Iterable[Tuple[str, Optional[str]]],
                        default_card: Optional[str] = None
                        ) -> Dict[Optional[str], List[str]]:
    """按卡片分组，保持清单原始顺序。"""
    groups: Dict[Optional[str], List[str]] = {}
    for path, card in items:
        key = (card or "").strip() or (default_card or "").strip() or None
        groups.setdefault(key, []).append(path)
    return groups


# ─── 自动分发：引擎池 + 书级分配 ─────────────────────────────────
#
# 并发单位是**书**，不是页：书 A 给 Paddle 云、书 B 给 MinerU，两本同时跑。
# 同一账号仍由 DocumentWindow 保证一次一本（并发的是不同引擎，不是同一账号的
# 多个上传）。

# 默认引擎池：**只放文档级云端**，逐页卡一律不进书级选型。
#
# Why（2026-11-26 实测事故）：池里塞了 xf-ocr / siliconflow-ocr / xiaomi-ocr 后，
# 4 本书被分给 4 家，其中两家逐页云端的请求发出后服务端不回包，一页要等满
# request_timeout 才换页——40 分钟零产出，整条 lane 被钉死。就算它们正常，
# 一本书 1000 页按逐页 2~3s/页也要 45 分钟，而文档级云 0.87s/页只要 15 分钟。
# 逐页兜底是 OCREngineRouter 的本地链职责（xiaomi→paddleocr→rapid），
# 不该在编排层再开一条 lane 重复它。
#
# 仍可用 config `ocr.engines.auto_dispatch.lane_order` 覆盖（临时救急时把某张卡
# 塞进来），但默认顺序必须是文档级；`_AUTO_SPEED_WEIGHT` 保证被塞进来的逐页卡
# 只会接小书。
AUTO_POOL_ORDER = (
    "paddle-cloud",      # 文档级，按页计费，实测 0.87s/页
    "mineru-ocr",        # 文档级，按份计费，表格最好但有 pending 卡死史
)

# 单页耗时相对权重（云端文档级 = 1）：只用于把大书分给快引擎，不做精确预测。
# 逐页卡保留权重是为了「用户手动塞进 lane_order」时仍能按真实速度分书——
# 注意它们的实际代价还包括「挂住时整页等满超时」，所以权重只增不减。
_AUTO_SPEED_WEIGHT = {
    "paddle-cloud": 1.0, "mineru-ocr": 1.0, "mineru": 1.0,
    "xf-ocr": 5.0, "siliconflow-ocr": 6.0, "modelbest-ocr": 5.0,
    "xiaomi-ocr": 6.0, "paddleocr": 20.0, "rapid-ocr": 30.0,
}


def auto_speed_weight(card_id: str) -> float:
    return _AUTO_SPEED_WEIGHT.get(str(card_id or "").strip(), 3.0)


def auto_pool_cards(order: Optional[Iterable[str]] = None,
                    max_lanes: int = 4) -> List[str]:
    """自动分发的候选卡顺序（截到 max_lanes）。"""
    seq = [str(c).strip() for c in (order or AUTO_POOL_ORDER) if str(c).strip()]
    try:
        limit = int(max_lanes)
    except (TypeError, ValueError):
        limit = 4
    return seq[:max(1, limit)]


# 卡片 id → 运行期 Key 所在环境变量（与 main._create_ocr_router 实际读的一致）。
# 本地卡（xiaomi-ocr / paddleocr）无 Key，不进这张表。
_AUTO_CARD_KEY_ENV = {
    "paddle-cloud": ("PADDLEOCR_API_TOKEN",),
    "mineru-ocr": ("MINERU_API_KEYS", "MINERU_API_KEY"),
    "xf-ocr": ("XF_MAAS_API_KEY",),
    "siliconflow-ocr": ("SILICONFLOW_API_KEY",),
    "modelbest-ocr": ("MODELBEST_API_KEY",),
}


def auto_card_ready(card_id: str, cards: Optional[Dict[str, Any]] = None,
                    env: Optional[Dict[str, str]] = None) -> bool:
    """卡片当前是否有跑起来的凭据：本地卡恒真，云卡看卡片 Key 或环境变量。

    只做「有没有 Key」的静态判断，不探测额度/冷却——那是各引擎自己的状态机。
    目的：避免自动分发把书分给一张必然不可用的卡，整本白等本地兜底。
    """
    cid = str(card_id or "").strip()
    if not cid:
        return False
    env_map = os.environ if env is None else env
    card = None
    for c in ((cards or {}).get("visual_cards") or []):
        if isinstance(c, dict) and (c.get("id") or "").strip() == cid:
            card = c
            break
    if card is None:
        return False
    if card.get("is_local") or (card.get("extra") or {}).get("local_server"):
        return True
    if str(card.get("api_key") or "").strip():
        return True
    names = _AUTO_CARD_KEY_ENV.get(cid)
    if not names:
        # 未登记 Key 变量的卡（编排层等）：不拦，交给 router 自己判可用性
        return True
    return any(str(env_map.get(n) or "").strip() for n in names)


def ready_auto_pool(order: Optional[Iterable[str]] = None, max_lanes: int = 4,
                    cards: Optional[Dict[str, Any]] = None,
                    env: Optional[Dict[str, str]] = None) -> List[str]:
    """候选池里真正有凭据的卡片（保持速度顺序）。"""
    return [cid for cid in auto_pool_cards(order, max_lanes)
            if auto_card_ready(cid, cards, env)]


def assign_books_to_engines(files: Iterable[str], pool: Iterable[str],
                            page_counts: Optional[Dict[str, int]] = None
                            ) -> Dict[str, str]:
    """把书分给引擎：大书先分，每次给「当前预计负载最小」的引擎。

    返回 ``{norm_file_key(路径): card_id}``。

    为什么不是纯轮转：池里云端文档级（约 0.87s/页）与本地/逐页（2~3s/页）差 2~3
    倍，纯轮转会让一本 500 页的大书落到慢引擎上成为长尾，整批完成时间被它拖住。
    按「页数 × 引擎速度权重」累加负载、每次选最轻的，等于一个简单的贪心均衡。
    """
    cards = [str(c) for c in (pool or []) if str(c)]
    if not cards:
        return {}
    counts = page_counts or {}
    load = {cid: 0.0 for cid in cards}
    mapping: Dict[str, str] = {}
    order = sorted(files, key=lambda p: max(1, int(counts.get(p, 1) or 1)),
                   reverse=True)
    for path in order:
        cid = min(cards, key=lambda c: load[c])
        mapping[norm_file_key(path)] = cid
        load[cid] += max(1, int(counts.get(path, 1) or 1)) * auto_speed_weight(cid)
    return mapping
