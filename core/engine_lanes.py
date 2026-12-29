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
from urllib.parse import urlsplit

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
                 status_cb: Optional[Callable[..., None]] = None,
                 stop_probe: Optional[Callable[[], bool]] = None):
        self.signal_path = signal_path
        self.poll_interval = max(0.05, float(poll_interval or 0.5))
        self.status_cb = status_cb
        # 停止探针：暂停期间也要能响应「停止/取消」，否则用户先暂停再点停止，
        # 线程会一直睡在暂停循环里（GUI 的停止只能靠杀进程）。
        self.stop_probe = stop_probe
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

    def wait_if_paused(self, *, file: Optional[str] = None,
                       stop_probe: Optional[Callable[[], bool]] = None) -> bool:
        """到书边界时调用：暂停中则阻塞，直到信号被删除。返回是否真的停过。

        暂停期间同时检查停止探针：用户先暂停再点停止时，这里必须让出控制权
        （返回后由调用方的 _skip_requested 处理跳过），不能永久睡在循环里。
        ``stop_probe`` 可按书传入（判断「当前这本是否被取消」）。
        """
        if not self.requested():
            return False
        probe = stop_probe or self.stop_probe
        self._status("暂停中", file=file)
        announced = False
        while self.requested():
            if probe is not None:
                try:
                    if probe():
                        self._status("继续（收到停止信号）", file=file)
                        return announced
                except Exception:  # noqa: BLE001 — 探针异常不阻断暂停语义
                    pass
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
    """出书线程池：与识别 lane 解耦，不占云端上传窗口。

    pending = 已提交但尚未完成（排队 + 在跑）的本数；线程安全。
    """

    def __init__(self, max_workers: int = 1):
        self._pool = ThreadPoolExecutor(
            max_workers=max(1, int(max_workers or 1)),
            thread_name_prefix="output-pool")
        # thread-safe: pending 的增减都在同一把锁内，Future 完成回调可能在工作线程触发
        self._lock = threading.Lock()
        self._pending = 0

    @property
    def pending(self) -> int:
        with self._lock:
            return self._pending

    def submit(self, fn, *args, **kwargs) -> Future:
        with self._lock:
            self._pending += 1
        try:
            future = self._pool.submit(fn, *args, **kwargs)
        except Exception:
            with self._lock:
                self._pending -= 1
            raise
        future.add_done_callback(self._on_done)
        return future

    def _on_done(self, _future: Future) -> None:
        with self._lock:
            self._pending = max(0, self._pending - 1)

    def shutdown(self, wait: bool = True):
        self._pool.shutdown(wait=wait)


# ─── 清单：按书选模型 ───────────────────────────────────────

def norm_file_key(path: str) -> str:
    """路径规范化键：大小写/相对路径/斜杠差异都不该造成匹配失败。"""
    try:
        return os.path.normcase(os.path.abspath(os.path.expanduser(str(path))))
    except Exception:  # noqa: BLE001
        return str(path)


def _parse_engine_manifest(path: str) -> Tuple[Optional[str], Dict[str, str], bool]:
    """解析 manifest，返回 (default, {规范化路径: card_id}, default 是否显式指定)。"""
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
    explicit = bool(data.get("default_explicit"))
    return (default.strip() if isinstance(default, str) and default.strip() else None), mapping, explicit


def read_engine_manifest(path: str) -> Tuple[Optional[str], Dict[str, str]]:
    """读取 ``--file-engines`` manifest，返回 (default, {规范化路径: card_id})。

    非法 JSON / 结构不符一律抛 ValueError（中文原因，调用方据此 exit 2）。
    """
    default, mapping, _ = _parse_engine_manifest(path)
    return default, mapping


def read_engine_manifest_ex(path: str) -> Tuple[Optional[str], Dict[str, str], bool]:
    """同 :func:`read_engine_manifest`，额外返回 default 是否由用户显式选定。"""
    return _parse_engine_manifest(path)


def resolve_card_for(path: str, manifest_map: Dict[str, str],
                     db_card: Optional[str],
                     default_card: Optional[str],
                     *, default_wins: bool = False) -> Optional[str]:
    """选卡优先级：manifest 行级 > 批次默认（仅显式选定） > files.ocr_card > 批次默认。

    ``files.ocr_card`` 记的是「上次实际跑的卡」，自动分发落到的引擎也会写进去；
    用户这次显式选了本批模型时，必须压过这条历史，否则改模型永远不生效。
    """
    hit = (manifest_map or {}).get(norm_file_key(path))
    if hit:
        return hit
    default = (default_card or "").strip()
    if default_wins and default:
        return default
    db_value = (db_card or "").strip()
    if db_value:
        return db_value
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
# 并发单位是**书**，不是页：书 A 给 MinerU，书 B 给被 lane_order 塞进来的另一家，
# 两本同时跑。同一账号仍由 DocumentWindow 保证一次一本（并发的是不同引擎，
# 不是同一账号的多个上传）。

# 默认引擎池：**4 家云**（2026-12-01 晚新增 PaddleOCR-VL / SoMark 后）。
#
# 语义（用户原话）：「不同的账号、不同的模型本身互相隔离 → 云之间实质并行，
# 但每一家内部严格一收一出」。并发单位是**书**：每条 lane 各领一本，
# 谁先跑完谁领下一本（AutoBookQueue），同一家云同时只有一本在跑。
#
# 顺位 = 质量/成本优先：MinerU（文档级，表格最好）→ PaddleOCR-VL（文档级）
# → SoMark（文档级，也可作 Xiaomi 前置救援）→ 讯飞（逐页，限免）。
# ★ModelBest（modelbest-ocr）2026-12-01 下线：历史 0 页产出，领走整本却在
#   识别阶段静默 0 页，最后在生成阶段才报「page_blocks 为空」。
# ★DeepSeek（deepseek-ocr）同日退出自动分发：正常页很快，但密页退化成 `}}}`，
#   一本 190 页能拖成 39 分钟最慢 lane；卡片保留供手动选择。
# ★硅基流动旧 siliconflow-ocr 已于 2026-11-26 下线：60s 读超时 + 熔断。
# ★逐页云优先接小额书：一本 1000 页按逐页 2~3s/页要 45 分钟，而文档级只要 15 分钟，
# 大书优先给文档级云（AUTO_LANE_PAGE_CAP 是取书优先线，不是硬门槛）。
AUTO_POOL_ORDER = (
    "mineru-ocr",        # 文档级，按份计费，表格最好但有 pending 卡死史
    "paddleocr-vl-1.8",  # 文档级，飞桨 AI Studio（25 页/块，随机 500 有重试）
    "somark-ocr",        # 文档级，SoMark（≤300 页/块；同时也可作 Xiaomi 前置替代）
    "xf-ocr",            # 逐页，讯飞 MaaS（限免至 2026-12-31）
)

# 旧卡片 id → 现行卡片 id（单一事实源）：用户 config.yaml / model_cards.json /
# 历史记账里仍可能写 1.6，统一归一化后再查白名单、Key 表与引擎映射。
LEGACY_CARD_IDS = {"paddleocr-vl-1.6": "paddleocr-vl-1.8"}


def canonical_card_id(card_id: str) -> str:
    """旧卡片 id 归一到现行 id，其余原样返回。"""
    cid = str(card_id or "").strip()
    return LEGACY_CARD_IDS.get(cid, cid)


# 文档级云（整本上传解析）：不设页数上限；其余都是逐页云。
# 云知声（unisound）走「整份上传 → 建任务 → 按页回填」，同属文档级；
# 自定义卡 id 靠 auto_is_document_level 的 card/engine 参数识别。
AUTO_DOCUMENT_CARDS = (
    "mineru-ocr", "mineru",
    "paddleocr-vl-1.8", "paddleocr-vl",
    "somark-ocr", "somark",
    "u2-ocr", "unisound",
    # TeleOCR-Parse：可显式写进 lane_order，但不在默认 AUTO_POOL_ORDER。
    "teleocr-parse",
)

# 有真实适配器的卡片 id = main._create_ocr_router 的 engine_map 里会出现的键。
# ★这是「能不能跑」的唯一判据：卡片只存在于 model_cards.json 不代表可用。
# 2026-11-29 实测：用户自建卡 u2-ocr（custom_1795848732）有 Key、下拉里能选，
# 但 engine_map 查不到 → 静默退回本地 PaddleOCR，界面和统计还显示那张卡。
# 加引擎时必须同步：main._create_ocr_router 的注册 + 这里 + GUI 测试分支。
ADAPTER_CARDS = frozenset({
    "auto-ocr", "auto",          # 编排层（AutoDispatchEngine），不是具体引擎
    "mineru-ocr",                # 文档级云端
    "u2-ocr",                    # 云知声异步文档解析（unisound，官方 model u2-ocr）
    "paddleocr-vl-1.8",          # 飞桨 AI Studio 文档级（手动选卡）
    "somark-ocr",                # SoMark 文档级（手动选卡）
    "teleocr-parse",             # 天翼星辰 TeleOCR-Parse（手动选卡，不进默认池）
    "xf-ocr", "modelbest-ocr", "deepseek-ocr",   # 逐页云端（extra_engines 工厂）
    "xiaomi-ocr", "paddleocr", "rapid-ocr",      # 本地
})

# 有真实实现的引擎 id（落库统计用的名字）。自建卡靠 ``extra.engine`` 绑定，
# 卡片 id 是用户本机的 ``custom_<ts>``，不能进上面那张静态卡片表。
ADAPTER_ENGINES = frozenset({
    "auto", "mineru", "unisound", "xf-ocr", "modelbest", "deepseek",
    "paddleocr-vl", "somark", "teleocr-parse", "xiaomi", "paddleocr", "rapid",
})


def is_unisound_endpoint(base_url: Any) -> bool:
    """Base URL 是否指向云知声 MaaS（按主机名判定，不做子串匹配）。

    ``gw.corp/unisound.com``、``unisound.com.example`` 这类「路径或域名里恰好
    出现 unisound.com」的地址不算，避免把别家网关误判成云知声。
    """
    text = str(base_url or "").strip()
    if not text:
        return False
    if "://" not in text:
        text = "https://" + text
    try:
        host = (urlsplit(text).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return host == "unisound.com" or host.endswith(".unisound.com")


def card_engine_id(card: Any) -> str:
    """卡片实际绑定的引擎 id：显式 ``extra.engine`` 优先，云知声按端点推断。

    GUI 新增自建卡不会自动写 ``extra.engine``；只要 Base URL 指向 unisound.com
    （或声明 ``extra.ocr_api=unisound_async``），就等价于绑定 ``unisound``，
    否则「加了云知声卡仍进不了自动分发候选」。
    """
    if not isinstance(card, dict):
        return ""
    extra = card.get("extra") or {}
    bound = str(extra.get("engine") or "").strip()
    if bound:
        return bound
    kind = str(extra.get("ocr_api") or "").strip().lower()
    base = card.get("base_url") or extra.get("base_url") or ""
    if kind == "unisound_async" or is_unisound_endpoint(base):
        return "unisound"
    return ""


def card_has_adapter(card_id: str, card=None) -> bool:
    """该卡片是否有引擎适配器（能否真的拿来识别）。

    ``card`` 可传卡片 dict：自建卡没有静态卡片 id，靠 ``extra.engine`` 或
    （云知声）端点推断绑定到 ``ADAPTER_ENGINES`` 里已实现的引擎。
    """
    cid = canonical_card_id(card_id)
    if not cid:
        return False
    if cid in ADAPTER_CARDS or cid in ADAPTER_ENGINES:
        return True
    return card_engine_id(card) in ADAPTER_ENGINES


# ── 卡片接口协议（单一事实源）───────────────────────────────────────────
# 「协议」= 调用形态，既不是 URL 也不是模型名：
#   orchestrator   编排层，无自有端点（auto-ocr）
#   local          本地进程，无网络鉴权
#   doc_async      提交任务 → 轮询 → 下载结果（MinerU / PaddleOCR-VL / SoMark / 云知声）
#   openai_chat    OpenAI 兼容 /chat/completions 多模态（逐页引擎）
#   layout_parsing 同步 POST {base}/layout_parsing（历史遗留，需显式声明）
#   unknown        判不出来 → 调用方提示补 extra.api_protocol
# ★2026-12-08 之前 gui._do_test_connection 把「判不出来」兜底成 layout_parsing，
#   把两张异步文档卡打成 405/404（PaddleOCR-VL / SoMark）。这里禁止再默认。
PROTOCOLS = frozenset({
    "orchestrator", "local", "doc_async", "openai_chat",
    "layout_parsing", "unknown",
})

_BUILTIN_PROTOCOLS = {
    "auto-ocr": "orchestrator",
    "auto": "orchestrator",
    "xiaomi-ocr": "local",
    "rapid-ocr": "local",
    "paddleocr": "local",
    "mineru-ocr": "doc_async",
    "u2-ocr": "doc_async",
    "unisound": "doc_async",
    "paddleocr-vl-1.8": "doc_async",
    "somark-ocr": "doc_async",
    "teleocr-parse": "doc_async",
    "xf-ocr": "openai_chat",
    "deepseek-ocr": "openai_chat",
}

# 这些主机的自建卡默认按「异步文档任务」对待：同步 layout_parsing 一定 404/405。
_DOC_ASYNC_HOSTS = frozenset({
    "paddleocr.aistudio-app.com", "somark.cn", "mineru.net",
    "api-maas.teleai.com.cn",
})


def url_host(url: Any) -> str:
    """URL 主机名（小写、去尾点）；空串/非法地址返回空串。"""
    text = str(url or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = "https://" + text
    try:
        return (urlsplit(text).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def card_api_protocol(card: Any) -> str:
    """判定卡片的接口协议，未知返回 ``unknown``（绝不兜底 layout_parsing）。

    判定顺序：``extra.api_protocol`` 显式声明 → 内置卡 id → 引擎绑定 →
    URL 形态。显式声明最高优先级，便于用户为自建卡指定。
    """
    if not isinstance(card, dict):
        return "unknown"
    extra = card.get("extra") or {}
    declared = str(extra.get("api_protocol") or "").strip().lower()
    if declared in PROTOCOLS and declared != "unknown":
        return declared
    if card.get("is_local"):
        return "local"
    cid = canonical_card_id(card.get("id"))
    if cid in _BUILTIN_PROTOCOLS:
        return _BUILTIN_PROTOCOLS[cid]
    engine = card_engine_id(card)
    if engine in _BUILTIN_PROTOCOLS:
        return _BUILTIN_PROTOCOLS[engine]
    base = card.get("base_url") or extra.get("base_url") or ""
    if is_unisound_endpoint(base):
        return "doc_async"
    host = url_host(base)
    if host in _DOC_ASYNC_HOSTS or host.endswith(".somark.cn"):
        return "doc_async"
    if str(base).strip().rstrip("/").lower().endswith("/chat/completions"):
        return "openai_chat"
    return "unknown"


def primary_card_problem(card_id: str, built_ids,
                         card: Optional[Dict[str, Any]] = None) -> Tuple[str, str]:
    """指定卡片能否当主引擎：``(问题类型, 说明)``，可解析时返回 ``("", "")``。

    两类问题要分开，处置完全不同：
    - ``no_adapter``：卡片只存在于 model_cards.json，代码里没有引擎实现。
      以前会静默退回本地 PaddleOCR（界面/统计仍显示那张卡），必须启动即失败。
    - ``not_built``：有实现但这次没构建成功（缺 Key / 依赖缺失）。
      保留原降级行为，但调用方必须显式告警，不能让人以为在用那张卡。

    ``card`` 传入卡片 dict 时按 ``extra.engine``/云知声端点判定绑定：
    自建卡的 id 是 ``custom_<ts>``，只看 id 会误报「没有适配器」并整批启动失败。
    """
    cid = str(card_id or "").strip()
    built = {str(x) for x in (built_ids or [])}
    if not cid or cid in built or cid in ("auto-ocr", "auto"):
        return "", ""
    if not card_has_adapter(cid, card):
        # 只列卡片 id（engine_map 里还有 engine_id 别名，列出来会让人更困惑）
        choices = sorted(x for x in built if x in ADAPTER_CARDS)
        return "no_adapter", (
            f"卡片 {cid!r} 没有 OCR 适配器，不能作为识别引擎"
            f"（可用: {', '.join(choices) or '无'}）")
    return "not_built", f"卡片 {cid!r} 的引擎未构建成功（缺 Key/依赖）"
# 逐页云单本页数上限：超过就不分给它（大书留给文档级云）。
# 300 页按逐页 2~3s/页 ≈ 10~15 分钟，与 MinerU 一本中等书同量级；
# 再大就会把整批完成时间拖在这条逐页 lane 上。
AUTO_LANE_PAGE_CAP = 300

# 单页耗时相对权重（云端文档级 = 1）：只用于把大书分给快引擎，不做精确预测。
# 逐页卡保留权重是为了「用户手动塞进 lane_order」时仍能按真实速度分书——
# 注意它们的实际代价还包括「挂住时整页等满超时」，所以权重只增不减。
_AUTO_SPEED_WEIGHT = {
    "mineru-ocr": 1.0, "mineru": 1.0,
    "xf-ocr": 4.0, "modelbest-ocr": 5.0, "deepseek-ocr": 4.0,
    "xiaomi-ocr": 6.0, "paddleocr": 20.0, "rapid-ocr": 30.0,
}


def auto_is_document_level(card_id: str, card: Optional[Dict[str, Any]] = None,
                           engine: Any = None) -> bool:
    """该 lane 是否整份上传（文档级），从而不受逐页 300 页上限约束。

    ``card``：自定义卡 id 先按端点归一成引擎 id（``custom_<ts>`` → unisound）；
    ``engine``：路由层已构建的引擎实例，``document_level=True`` 即文档级——
    新增文档级引擎不用再回来改这张表。
    """
    cid = canonical_card_id(card_id)
    if cid in AUTO_DOCUMENT_CARDS:
        return True
    if isinstance(card, dict) and card_engine_id(card) in AUTO_DOCUMENT_CARDS:
        return True
    return bool(getattr(engine, "document_level", False))


def auto_lane_page_cap(card_id: str, card: Optional[Dict[str, Any]] = None,
                       engine: Any = None) -> int:
    """该引擎能领多大页数的书。0 = 不限（文档级云）。"""
    return 0 if auto_is_document_level(card_id, card, engine) else AUTO_LANE_PAGE_CAP


def auto_speed_weight(card_id: str) -> float:
    return _AUTO_SPEED_WEIGHT.get(str(card_id or "").strip(), 3.0)


def auto_pool_cards(order: Optional[Iterable[str]] = None,
                    max_lanes: int = 4,
                    cards: Optional[Dict[str, Any]] = None) -> List[str]:
    """自动分发的候选卡顺序（截到 max_lanes）。

    `order` 由 config.lane_order 提供；未配置时按当前卡片动态发现，
    这样新加的云卡不会因为白名单没改而被 silently 排除。
    """
    seq = [canonical_card_id(c) for c in (order or auto_pool_candidates(cards))
           if str(c).strip()]
    seq = [c for c in dict.fromkeys(seq) if c not in RETIRED_CARDS]
    try:
        limit = int(max_lanes)
    except (TypeError, ValueError):
        limit = 4
    return seq[:max(1, limit)]


# 已下线 / 已退出自动分发的引擎：旧卡片、旧 config 里即使还留着，也绝不进池。
# paddle-cloud：AI Studio 随机 500；siliconflow-ocr：60s 超时 + 熔断；
# modelbest-ocr：识别 0 页；deepseek-ocr：密页复读拖慢整批（卡片保留手动可选）。
RETIRED_CARDS = frozenset({
    "paddle-cloud", "siliconflow-ocr", "modelbest-ocr", "deepseek-ocr"})

_LOCAL_AUTO_ENGINES = frozenset({"xiaomi", "paddleocr", "rapid"})
_ORCHESTRATOR_CARDS = frozenset({"auto-ocr", "auto"})


def auto_pool_candidates(cards: Optional[Dict[str, Any]] = None) -> tuple[str, ...]:
    """当前可作为自动分发候选的卡片 id（默认顺序优先，再发现新增云卡）。

    GUI 过去只读 `AUTO_POOL_ORDER`，新加的 PaddleOCR-VL / SoMark 有适配器也
    显示不出来。这里按「有真实适配器 + 非退役 + 非本地/编排层」动态发现，
    自建卡靠 `extra.engine` 绑定时同样能被发现。

    同一引擎只保留一张卡：引擎实例按引擎 id 建（`engine_map` 一个 id 一个实例），
    两张卡绑到同一个 unisound 时，第二张会用第一张的 Key/账号跑、还会共用
    提交账本，所以宁可只留第一张并告警，也不让 lane_order 选到它。
    """
    seq = list(AUTO_POOL_ORDER)
    seen = {canonical_card_id(c) for c in seq}
    visual = [c for c in ((cards or {}).get("visual_cards") or [])
              if isinstance(c, dict)]
    by_id = {canonical_card_id(c.get("id")): c for c in visual
             if canonical_card_id(c.get("id"))}
    taken_engines = {
        card_engine_id(by_id[cid]) or cid for cid in seq if cid in by_id}
    for card in visual:
        cid = canonical_card_id(card.get("id"))
        if not cid or cid in seen or cid in RETIRED_CARDS or cid in _ORCHESTRATOR_CARDS:
            continue
        engine_id = card_engine_id(card) or cid
        extra = card.get("extra") or {}
        if (card.get("is_local") or extra.get("local_server")
                or engine_id in _LOCAL_AUTO_ENGINES):
            continue
        if not card_has_adapter(cid, card):
            continue
        if engine_id in taken_engines:
            logger.warning(
                "自动分发：卡片 %s 与已有卡共用引擎 %s，只保留先出现的那张"
                "（第二张的 Key/模型不会生效）", cid, engine_id)
            continue
        seq.append(cid)
        seen.add(cid)
        taken_engines.add(engine_id)
    return tuple(seq)


# 卡片 id → 运行期 Key 所在环境变量（与 main._create_ocr_router 实际读的一致）。
# 本地卡（xiaomi-ocr / paddleocr）无 Key，不进这张表。
_AUTO_CARD_KEY_ENV = {
    "mineru-ocr": ("MINERU_API_KEYS", "MINERU_API_KEY"),
    "paddleocr-vl-1.8": ("PADDLE_AISTUDIO_TOKEN",),
    "somark-ocr": ("SOMARK_API_KEY",),
    "teleocr-parse": ("TELEOCR_API_KEYS", "TELEOCR_API_KEY"),
    "custom_1796122902": ("CARD_KEY_CUSTOM_1796122902", "U2OCR_API_KEY"),
    "xf-ocr": ("XF_MAAS_API_KEY",),
    "modelbest-ocr": ("MODELBEST_API_KEY",),
    "deepseek-ocr": ("SILICONFLOW_EVAL_KEY",),
}


def auto_card_ready(card_id: str, cards: Optional[Dict[str, Any]] = None,
                    env: Optional[Dict[str, str]] = None) -> bool:
    """卡片当前是否有跑起来的凭据：本地卡恒真，云卡看卡片 Key 或环境变量。

    只做「有没有 Key」的静态判断，不探测额度/冷却——那是各引擎自己的状态机。
    目的：避免自动分发把书分给一张必然不可用的卡，整本白等本地兜底。
    """
    cid = canonical_card_id(card_id)
    if not cid or cid in RETIRED_CARDS:
        return False
    env_map = os.environ if env is None else env
    card = None
    for c in ((cards or {}).get("visual_cards") or []):
        if isinstance(c, dict) and canonical_card_id(c.get("id")) == cid:
            card = c
            break
    if card is None:
        return False
    if card.get("is_local") or (card.get("extra") or {}).get("local_server"):
        return True
    if str(card.get("api_key") or "").strip():
        return True
    names = list(_AUTO_CARD_KEY_ENV.get(cid) or ())
    # 自建卡（或用户改过变量名的卡）把 Key 变量名写在卡片 api_key_env：
    # 与静态映射一起判断；实际是否可用最终仍由构建器/探测层把关。
    card_env = str(card.get("api_key_env")
                   or (card.get("extra") or {}).get("api_key_env") or "").strip()
    if card_env and card_env not in names:
        names.append(card_env)
    if not names:
        return False
    return any(str(env_map.get(n) or "").strip() for n in names)


def ready_auto_pool(order: Optional[Iterable[str]] = None, max_lanes: int = 4,
                    cards: Optional[Dict[str, Any]] = None,
                    env: Optional[Dict[str, str]] = None) -> List[str]:
    """候选池里真正有凭据的卡片（保持速度顺序）。"""
    return [cid for cid in auto_pool_cards(order, max_lanes, cards=cards)
            if auto_card_ready(cid, cards, env)]


class AutoBookQueue:
    """动态取书队列：lane 跑完一本再来领下一本，谁空谁领。

    为什么不是开跑前静态分死：各家云速度差 3~6 倍，静态分书会让快 lane 早早
    干完闲着、慢 lane 压着几本长尾——整批完成时间被最慢那条钉住。动态取书下
    「完成的书往后去」，快 lane 自动多吃。

    取书规则：按页数从大到小排队；文档级云（cap=0）不限页数，逐页云**优先**领
    ≤ cap 页的书（大书留给文档级），只剩大书时兜底领一本，不再空转。
    队列为空时 ``take`` 返回 None = 该 lane 收工。
    """

    def __init__(self, files: Iterable[str],
                 page_counts: Optional[Dict[str, int]] = None):
        counts = page_counts or {}
        items = [(str(p), max(1, int(counts.get(p, 1) or 1)))
                 for p in (files or []) if str(p or "").strip()]
        items.sort(key=lambda x: x[1], reverse=True)  # 大书先出队，快引擎先吃
        self._items: List[Tuple[str, int]] = items
        self._pages: Dict[str, int] = dict(items)
        self._total = len(items)
        self._lock = threading.Lock()

    def put_back(self, path: str) -> None:
        """把领到的书放回队列（引擎临时不可用时用，别让一本书跟着废 lane 耗掉）。"""
        key = str(path or "")
        if not key:
            return
        with self._lock:
            pages = self._pages.get(key, 1)
            self._items.append((key, pages))
            self._items.sort(key=lambda x: x[1], reverse=True)

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)

    @property
    def total(self) -> int:
        return self._total

    def remaining(self) -> List[str]:
        with self._lock:
            return [p for p, _ in self._items]

    def take(self, card_id: str, page_cap: Optional[int] = None
             ) -> Optional[str]:
        """领下一本符合条件的书；没有则 None。

        逐页云**优先**领 ≤ cap 页的小书（大书按逐页耗时会拖成长尾），但队列里
        只剩大书时也兜底领一本——「自动分发」的承诺是让每家云都有活干，
        不是让小书被挑完后剩下的 lane 空转退出（2026-11-26 实测：4 本书
        517/415/390/260 页，300 页上限把 3 本挡掉，2 条 lane 开跑即空转）。
        """
        cap = auto_lane_page_cap(card_id) if page_cap is None else int(page_cap or 0)
        with self._lock:
            for i, (path, pages) in enumerate(self._items):
                if cap and pages > cap:
                    continue
                self._items.pop(i)
                return path
            if not cap or not self._items:
                return None
            path, pages = self._items.pop(0)  # 兜底：领剩下最大的一本
            logger.info("队列只剩大书：%s 兜底领 %d 页（优先线 %d 页）",
                        card_id, pages, cap)
            return path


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
