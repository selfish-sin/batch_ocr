"""
通用多层 LLM cascade provider
负责：OpenAI-compatible chat.completions 调用 + 层间降级 + 有限重试 + usage 记账。

设计约束（.zcode/plans/v2-refactor-final.md T1）：
- 错误一律返回 {"error_type": ...} 不抛异常，让上层兜底（项目硬约定）
- 单层内网络/限流类错误指数退避重试 max_retries 次；JSON 解析失败不重试网络
- 带 retry_feedback 时可对同层重问一次（把反馈拼进 user 消息）
- 错误分类与各引擎适配器单点统一（本模块为唯一定义处）
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    import requests  # 函数内延迟导入；此处仅让字符串注解可被静态检查解析

from core.runtime_paths import writable_root

# 模型卡属于用户配置：冻结态读 EXE 同目录，源码态仍是项目根
PROJECT_ROOT = writable_root()

# 可重试的错误类型：网络/限流/服务端抖动，重试有意义。
# timeout 不在其中：单次调用到点必须硬切下一层，不能在本层再等一轮
# （2026-12-05 用户要求 120s 硬超时）。
_RETRYABLE_ERRORS = {"network_error", "rate_limited", "server_error"}

# 单次调用硬超时的下限（秒）：配置写成 0/负数时不至于秒断
_MIN_TIMEOUT_SEC = 5.0

# 整本生成预算到点后的统一错误类型：走上层既有降级出书路径，不再发新请求
_BUDGET_ERROR = "generation_budget_exceeded"
BUDGET_ERROR_TYPE = _BUDGET_ERROR  # 供 pipeline/报告共用同一错误口径

class _SharedLimiter:
    """稳定对象的共享限流器：限额只能收紧，不能换对象。

    换了对象会让已持有旧引用的 cascade 继续按旧 QPM 放行；这里用同一对象
    内调整 interval / max_concurrent，确保进程内所有同键调用共用一把闸。
    """

    def __init__(self, qpm: int, max_concurrent: int):
        self.qpm = max(1, int(qpm))
        self.max_concurrent = max(1, int(max_concurrent))
        self._interval = 60.0 / self.qpm
        self._active = 0
        self._last_call = 0.0
        self._cond = threading.Condition()

    def tighten_to(self, qpm: int, max_concurrent: int) -> None:
        with self._cond:
            new_qpm = min(self.qpm, max(1, int(qpm)))
            if new_qpm != self.qpm:
                self.qpm = new_qpm
                self._interval = max(self._interval, 60.0 / new_qpm)
            self.max_concurrent = min(self.max_concurrent,
                                      max(1, int(max_concurrent)))
            self._cond.notify_all()

    def acquire(self) -> None:
        while True:
            with self._cond:
                while self._active >= self.max_concurrent:
                    self._cond.wait()
                now = time.monotonic()
                wait = self._interval - (now - self._last_call)
                if wait <= 0:
                    self._last_call = now
                    self._active += 1
                    return
            time.sleep(wait)

    def release(self) -> None:
        with self._cond:
            self._active = max(0, self._active - 1)
            self._cond.notify_all()


# 结构层限流注册表（进程级）：出书并发提高后，同一 base_url+model 必须
# 共用 QPM/并发槽位，否则每本书新建 cascade 会把端点限流按书本数放大。
# 只存端点与模型，不存 api_key/name，避免配置或日志泄露 Key。
_SHARED_LIMITERS: dict[tuple[str, str], dict] = {}
_SHARED_LIMITERS_LOCK = threading.Lock()


def _limiter_key(layer: LLMLayer) -> tuple[str, str]:
    return (str(getattr(layer, "base_url", "") or "").rstrip("/"),
            str(getattr(layer, "model", "") or ""))


def _shared_limiter(layer: LLMLayer) -> _SharedLimiter:
    """取共享限流器；同键不同配置只收紧旧对象，绝不替换对象。"""
    key = _limiter_key(layer)
    qpm = max(1, int(getattr(layer, "qpm", 30) or 30))
    max_concurrent = max(1, int(getattr(layer, "max_concurrent", 2) or 2))
    with _SHARED_LIMITERS_LOCK:
        entry = _SHARED_LIMITERS.get(key)
        if entry is None:
            limiter = _SharedLimiter(qpm, max_concurrent)
            entry = {"limiter": limiter, "qpm": limiter.qpm,
                     "max_concurrent": limiter.max_concurrent}
            _SHARED_LIMITERS[key] = entry
            return limiter
        entry["limiter"].tighten_to(qpm, max_concurrent)
        entry["qpm"] = entry["limiter"].qpm
        entry["max_concurrent"] = entry["limiter"].max_concurrent
        return entry["limiter"]


# 层冷却：额度/鉴权/缺 Key 属于进程级事实，后续书本不该本本重试。
# 不存 api_key 值，只存「是否配了 Key」——用户补 Key 后冷却键自然变化。
_LAYER_COOLDOWN_ERRORS = {"quota_error", "auth_error", "missing_api_key"}
_LAYER_COOLDOWNS: dict[tuple[tuple[str, str], bool], tuple[float, str]] = {}
_LAYER_COOLDOWNS_LOCK = threading.Lock()


def _cooldown_key(layer: LLMLayer) -> tuple[tuple[str, str], bool]:
    return (_limiter_key(layer), bool(getattr(layer, "api_key", "")))


def _layer_cooldown(key: tuple[tuple[str, str], bool]) -> tuple[float, str] | None:
    with _LAYER_COOLDOWNS_LOCK:
        item = _LAYER_COOLDOWNS.get(key)
        if item is None:
            return None
        if item[0] <= time.monotonic():
            _LAYER_COOLDOWNS.pop(key, None)
            return None
        return item


def _mark_layer_cooldown(key: tuple[tuple[str, str], bool], error_type: str,
                         cooldown_sec: float) -> None:
    if cooldown_sec <= 0 or error_type not in _LAYER_COOLDOWN_ERRORS:
        return
    until = time.monotonic() + cooldown_sec
    with _LAYER_COOLDOWNS_LOCK:
        old = _LAYER_COOLDOWNS.get(key)
        # 已有更晚的截止时间不被缩短（多本书同时撞错时取最保守）。
        if old is None or old[0] < until:
            _LAYER_COOLDOWNS[key] = (until, error_type)


def _reset_shared_state() -> None:
    """仅供测试清理进程级注册表；生产路径不调用。"""
    with _SHARED_LIMITERS_LOCK:
        _SHARED_LIMITERS.clear()
    with _LAYER_COOLDOWNS_LOCK:
        _LAYER_COOLDOWNS.clear()


def build_retry_session() -> "requests.Session":
    """构建带自动重试的 requests Session（应对间歇性网络抖动）。

    MinerU 云适配器与本模块共用同一实现（单点定义）。
    """
    import requests
    from requests.adapters import HTTPAdapter
    try:
        from urllib3.util.retry import Retry
    except ImportError:
        from requests.packages.urllib3.util.retry import Retry

    session = requests.Session()
    retry_strategy = Retry(
        total=3,
        connect=2,                  # 连接失败/代理抖动重试
        read=0,                     # 读超时不重试：layout_parsing 单次可超 60s，
                                    # read 重试会把一次调用挂成 3×60s 占死并发槽
                                    # （max_concurrent=2）并放大 429 雪崩（09-05 实测）
        status=2,
        backoff_factor=2,           # 1s → 2s → 4s
        status_forcelist=[502, 503, 504],
        allowed_methods=["POST"],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(
        max_retries=retry_strategy,
        pool_connections=1,
        pool_maxsize=2,
    )
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def classify_llm_error(status_code=None, body="", exception=None, *,
                       has_api_key=True, code_prefix="llm") -> dict:
    """把 LLM API 失败原因归类，方便日志/报告统计。

    单点定义：各调用方（结构层、MinerU 适配器）直接使用本函数并传各自前缀；
    vlm/struct 层用前缀 llm，mineru 用前缀 mineru。
    GLM-OCR 适配器已于 2026-10-08 删除（额度耗尽），其前缀 glm 的历史记账行
    仍按本函数的分类口径解读，故 code_prefix="glm" 的行为不得改动。
    """
    text = (body or "")
    if exception is not None:
        text = f"{type(exception).__name__}: {exception}"
    low = text.lower()

    if not has_api_key:
        error_type = "missing_api_key"
    elif status_code == 429 or "429" in low or "rate" in low or "限流" in text:
        error_type = "rate_limited"
    elif status_code == 403 and not text.strip():
        # 空 body 的 403 是边缘/WAF 限流，不是鉴权失败：MinerU 的鉴权/额度错误
        # 会回带 code/msg 的 JSON（实测 2026-12-01：三把 key 各吃一次空 403 被
        # 判死，整本 182 页白跑，事后 key 全部有效）。按可重试处理。
        error_type = "rate_limited"
    elif status_code in (401, 403) or "unauthorized" in low or "forbidden" in low or "鉴权" in text or "权限" in text:
        error_type = "auth_error"
    elif status_code == 404:
        error_type = "endpoint_error"
    elif status_code and status_code >= 500:
        error_type = "server_error"
    elif any(k in low for k in ["sensitive", "violation", "illegal", "risk", "policy"]) or any(k in text for k in ["敏感", "内容安全", "安全审核", "违规", "风险"]):
        error_type = "sensitive_content"
    elif any(k in low for k in ["timeout", "connection", "connectionreset", "ssl", "proxy"]):
        # SSL/代理/超时/连接重置都是网络层问题，不是敏感内容
        error_type = "network_error"
    elif any(k in low for k in ["quota", "balance", "insufficient"]) or any(k in text for k in ["余额", "额度", "欠费"]):
        error_type = "quota_error"
    elif status_code and 400 <= status_code < 500:
        error_type = "bad_request"
    else:
        # 前缀区分来源（glm 保持旧值 unknown_glm_error，避免日志口径漂移）
        error_type = f"unknown_{code_prefix}_error"

    return {
        "error_type": error_type,
        "error_code": f"{code_prefix}_{error_type}",
        "error": text[:200] if text else f"HTTP {status_code}" if status_code else error_type,
    }


def parse_json_loose(text: str) -> dict | None:
    """宽松 JSON 解析：剥 markdown 围栏、截取首尾大括号间内容。

    LLM 常在 JSON 外加解释文字或 ```json 围栏，这里都容忍；
    解析失败返回 None（由调用方决定降级/重问）。
    """
    if not isinstance(text, str) or not text.strip():
        return None
    s = text.strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", s)
        s = re.sub(r"\s*```\s*$", "", s)
    i, j = s.find("{"), s.rfind("}")
    if i >= 0 and j > i:
        s = s[i:j + 1]
    try:
        data = json.loads(s)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


@dataclass
class LLMLayer:
    """cascade 的一层：一个 OpenAI-compatible 端点。"""
    base_url: str
    api_key: str
    model: str
    temperature: float = 0.0
    # 结构恢复单次要生成大 JSON（30+ 章 × 条目），4096 会掐断输出
    # （K3 温病学实跑：截断的 JSON 解析失败→整层降级）——默认给 8192
    max_tokens: int = 8192
    # 单次调用硬超时（秒）：到点直接判 timeout、切下一层，不在本层重试。
    # 2026-12-05 用户要求：结构分析最多等 120s，不能无限等（原读超时 300s，
    # 且超时被当成可重试错误，同层再等一轮）。需要长输出的层可在
    # model_cards.json 用 timeout_sec 单独放宽。
    timeout_sec: float = 120.0
    qpm: int = 30
    max_concurrent: int = 2
    name: str = ""          # 报告显示名，缺省用 model
    # 推理模型的关思考开关（OpenAI 风格 "none"）：deepseek-v4-flash-free 等
    # 不关会把全部 token 烧在 reasoning_content 上、正文永远为空（实测踩过）
    reasoning_effort: str | None = None

    @property
    def display_name(self) -> str:
        return self.name or self.model


class LLMCascade:
    """多层 LLM 调用器：逐层尝试，层内有限重试，全败返回 error_type 不抛。"""

    def __init__(self, layers: list[LLMLayer | dict] | None, *,
                 session=None, sleep=None, on_event=None,
                 deadline: float | None = None,
                 cooldown_sec: float = 1800.0,
                 budget_limit_sec: float | None = None,
                 budget_started: float | None = None):
        self.layers: list[LLMLayer] = []
        for l in layers or []:
            self.layers.append(l if isinstance(l, LLMLayer) else LLMLayer(**l))
        self._session = session if session is not None else build_retry_session()
        # sleep 可注入：单测不真等退避
        self._sleep = sleep or time.sleep
        # 层决策回调（可选）：把「正在调哪层/超时/失败/切换」报给前端日志。
        # 回调异常不能影响调用（进度展示是旁路）。
        self._on_event = on_event
        # 整本生成预算（monotonic 截止时刻）；None = 不限制。
        # budget_started/budget_limit_sec 由 pipeline 用 generate() 入口口径传入，
        # 事件与错误消息必须报「整本 300s / 已用多少」，不能报 cascade 创建后的剩余值。
        self._deadline = deadline
        self._budget_started = (budget_started if budget_started is not None
                                else time.monotonic())
        self._budget_limit_sec = budget_limit_sec
        self._budget_emitted = False
        self._cooldown_sec = max(0.0, float(cooldown_sec or 0.0))
        self._limiters = [_shared_limiter(l) for l in self.layers]
        self._usage_log: list[dict] = []
        self._usage_lock = threading.Lock()

    def _emit(self, payload: dict):
        if self._on_event is None:
            return
        try:
            self._on_event(payload)
        except Exception:
            pass

    def _budget_error(self, *, limit_sec: float | None = None) -> dict:
        """预算到点：只发一次事件 + usage，返回统一错误让上层走降级。"""
        limit = (self._budget_limit_sec if self._budget_limit_sec is not None
                 else limit_sec)
        if limit is None:
            limit = 0.0
        limit = max(0.0, float(limit))
        elapsed = time.monotonic() - self._budget_started
        if not self._budget_emitted:
            self._budget_emitted = True
            self._push_usage({
                "layer": "generation_budget", "model": "", "attempt": 0,
                "ok": False, "error_type": _BUDGET_ERROR,
                "elapsed_sec": elapsed, "prompt_tokens": None,
                "completion_tokens": None, "total_tokens": None,
                "stage": "structure",
            })
            self._emit({"event": "llm_budget", "phase": "exhausted",
                        "budget_sec": round(limit, 1),
                        "elapsed_sec": round(elapsed, 1),
                        "reason": _BUDGET_ERROR})
        return {"error_type": _BUDGET_ERROR,
                "error": f"整本生成预算 {limit:g}s 已用完，按降级路径出书",
                "layer": "generation_budget"}

    # ---------- 对外主入口 ----------

    def chat_json(self, system: str, user: str, *,
                  max_retries: int = 1,
                  retry_feedback: str | None = None,
                  prefer_layer: int = 0) -> dict:
        """请求一个严格 JSON 对象。成功返回解析后的 dict；
        全层失败返回 {"error_type": ..., "error": ..., "layer": ...}，绝不抛异常。

        prefer_layer：起始层下标（按 %层数 轮转）。质检门失败重试时上层传入
        递增的轮次号——弱模型反复产出过不了门的 outline 时，让下一层先上，
        否则强层在有限轮次内永远轮不到（2026-08-27）。层间仍逐层降级兜底。
        """
        last_err = {"error_type": "no_layer", "error": "未配置任何可用的 LLM 层", "layer": None}
        if self._deadline is not None and time.monotonic() >= self._deadline:
            return self._budget_error()
        order = list(range(len(self.layers)))
        if order:
            shift = prefer_layer % len(order)
            order = order[shift:] + order[:shift]
        for idx in order:
            if self._deadline is not None and time.monotonic() >= self._deadline:
                return self._budget_error()
            result = self._chat_layer(idx, self.layers[idx], system, user,
                                      max_retries=max_retries,
                                      retry_feedback=retry_feedback,
                                      deadline=self._deadline)
            if "error_type" not in result:
                return result
            if result.get("error_type") == _BUDGET_ERROR:
                return dict(result)
            last_err = result
        return dict(last_err)

    def take_usage(self) -> list[dict]:
        """取出并清空 usage 记录（调用方持锁调用）。"""
        with self._usage_lock:
            items = self._usage_log
            self._usage_log = []
            return items

    # ---------- 内部 ----------

    def _push_usage(self, meta: dict):
        with self._usage_lock:
            self._usage_log.append(dict(meta))

    def _chat_layer(self, idx: int, layer: LLMLayer, system: str, user: str,
                    *, max_retries: int, retry_feedback: str | None,
                    deadline: float | None = None) -> dict:
        limiter = self._limiters[idx]
        label = layer.display_name
        configured_timeout = max(_MIN_TIMEOUT_SEC, float(layer.timeout_sec or 120.0))
        # 预算只剩不足一个最小超时时直接收口，不再发起请求
        if deadline is not None and deadline - time.monotonic() <= _MIN_TIMEOUT_SEC:
            return self._budget_error()
        timeout_sec = (min(configured_timeout, deadline - time.monotonic())
                       if deadline is not None else configured_timeout)
        # 冷却中的层：零请求跳过，但仍记账 + 事件，不能静默吞错
        cooldown = _layer_cooldown(_cooldown_key(layer))
        if cooldown is not None:
            remaining_sec = max(0.0, cooldown[0] - time.monotonic())
            self._push_usage({
                "layer": label, "model": layer.model, "attempt": 0,
                "ok": False, "error_type": cooldown[1], "elapsed_sec": 0.0,
                "prompt_tokens": None, "completion_tokens": None,
                "total_tokens": None, "stage": "structure",
            })
            self._emit({"event": "llm_layer", "phase": "skip", "reason": "cooldown",
                        "layer": label, "model": layer.model, "index": idx + 1,
                        "total": len(self.layers), "timeout": timeout_sec,
                        "error_type": cooldown[1], "elapsed": 0.0,
                        "cooldown_remaining_sec": round(remaining_sec, 1)})
            return {"error_type": cooldown[1],
                    "error": f"层冷却中（剩余 {remaining_sec:.0f}s）",
                    "layer": label}
        # 配置不全：直接跳到下一层（记账 missing_api_key）
        if not (layer.base_url and layer.api_key and layer.model):
            err = classify_llm_error(has_api_key=bool(layer.api_key), code_prefix="llm")
            _mark_layer_cooldown(_cooldown_key(layer), err["error_type"],
                                 self._cooldown_sec)
            self._push_usage({
                "layer": label, "model": layer.model, "attempt": 0,
                "ok": False, "error_type": err["error_type"], "elapsed_sec": 0.0,
                "prompt_tokens": None, "completion_tokens": None, "total_tokens": None,
                "stage": "structure",
            })
            self._emit({"event": "llm_layer", "phase": "skip", "layer": label,
                        "model": layer.model, "index": idx + 1,
                        "total": len(self.layers), "timeout": timeout_sec,
                        "error_type": err["error_type"], "elapsed": 0.0})
            return {"error_type": err["error_type"], "error": err["error"],
                    "layer": label}

        # 层开始事件：前端据此显示「正在调哪一层、超时多少秒」
        self._emit({"event": "llm_layer", "phase": "start", "layer": label,
                    "model": layer.model, "index": idx + 1,
                    "total": len(self.layers), "timeout": timeout_sec})
        attempt = 0
        reasked = False
        current_user = user
        while True:
            attempt += 1
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= _MIN_TIMEOUT_SEC:
                    return self._budget_error()
                timeout_sec = min(configured_timeout, remaining)
            limiter.acquire()
            if deadline is not None and time.monotonic() >= deadline:
                return self._budget_error()
            t0 = time.time()
            try:
                outcome = self._post_chat(layer, system, current_user,
                                          timeout_sec=timeout_sec)
            except Exception as e:  # requests 未装/代理炸等，归类为网络错误
                err = classify_llm_error(exception=e, code_prefix="llm")
                etype = err["error_type"]
                # 连接/读取超时属于「到点硬切」：不在本层重试，直接下一层
                if "timeout" in type(e).__name__.lower():
                    etype = "timeout"
                outcome = {"ok": False, "error_type": etype,
                           "error": err["error"], "retryable": etype in _RETRYABLE_ERRORS,
                           "usage_tokens": None}
            finally:
                limiter.release()
            elapsed = time.time() - t0
            if deadline is not None and time.monotonic() >= deadline:
                # 请求刚返回但整本预算已到：不再用这条结果继续重试/切层，
                # 直接按既有降级路径出书（用户要求「到点就切」）。
                self._emit({"event": "llm_layer", "phase": "budget", "layer": label,
                            "model": layer.model, "index": idx + 1,
                            "total": len(self.layers), "timeout": timeout_sec,
                            "elapsed": round(elapsed, 1), "attempt": attempt,
                            "error_type": _BUDGET_ERROR})
                return self._budget_error()

            if outcome["ok"]:
                data = outcome.get("data")
                if isinstance(data, dict):
                    self._push_usage({
                        "layer": label, "model": layer.model,
                        "attempt": attempt, "ok": True, "error_type": None,
                        "elapsed_sec": elapsed, **(outcome.get("usage_tokens") or {}),
                        "stage": "structure",
                    })
                    self._emit({"event": "llm_layer", "phase": "ok", "layer": label,
                                "model": layer.model, "index": idx + 1,
                                "total": len(self.layers), "timeout": timeout_sec,
                                "elapsed": round(elapsed, 1), "attempt": attempt})
                    return data
                # JSON 解析失败：不重试网络；带反馈可对同层重问一次
                if retry_feedback is not None and not reasked:
                    reasked = True
                    current_user = (
                        f"{user}\n\n你上一次的输出无法解析为 JSON。问题反馈：{retry_feedback}\n"
                        "请重新输出，只输出严格的 JSON 本身。"
                    )
                    continue
                self._push_usage({
                    "layer": label, "model": layer.model,
                    "attempt": attempt, "ok": False, "error_type": "json_parse_error",
                    "elapsed_sec": elapsed, "prompt_tokens": None,
                    "completion_tokens": None, "total_tokens": None, "stage": "structure",
                })
                self._emit({"event": "llm_layer", "phase": "fail", "layer": label,
                            "model": layer.model, "index": idx + 1,
                            "total": len(self.layers), "timeout": timeout_sec,
                            "elapsed": round(elapsed, 1), "attempt": attempt,
                            "error_type": "json_parse_error"})
                return {"error_type": "json_parse_error",
                        "error": "LLM 返回内容无法解析为 JSON",
                        "layer": label}

            # 请求失败：可重试错误在层内退避重试
            self._push_usage({
                "layer": label, "model": layer.model,
                "attempt": attempt, "ok": False,
                "error_type": outcome["error_type"], "elapsed_sec": elapsed,
                **(outcome.get("usage_tokens") or {}), "stage": "structure",
            })
            if outcome["error_type"] in _LAYER_COOLDOWN_ERRORS:
                _mark_layer_cooldown(_cooldown_key(layer), outcome["error_type"],
                                     self._cooldown_sec)
            if outcome.get("retryable") and attempt <= max_retries:
                # 指数退避：1s → 2s → 4s，封顶 8s
                self._sleep(min(2 ** (attempt - 1), 8))
                continue
            # 超时单独标 timeout：前端据此显示「硬切下一层」
            phase = "timeout" if outcome["error_type"] == "timeout" else "fail"
            self._emit({"event": "llm_layer", "phase": phase, "layer": label,
                        "model": layer.model, "index": idx + 1,
                        "total": len(self.layers), "timeout": timeout_sec,
                        "elapsed": round(elapsed, 1), "attempt": attempt,
                        "error_type": outcome["error_type"]})
            return {"error_type": outcome["error_type"], "error": outcome.get("error", ""),
                    "layer": label}

    def _post_chat(self, layer: LLMLayer, system: str, user: str,
                   timeout_sec: float | None = None) -> dict:
        """发一次 chat.completions 请求。返回:
        {"ok": True, "data": dict|None, "usage_tokens": {...}}  或
        {"ok": False, "error_type", "error", "retryable", "usage_tokens"}

        单次调用有硬超时（layer.timeout_sec，默认 120s）：到点立即返回 timeout，
        由 cascade 切下一层。requests 自身的 read timeout 只约束「多久没数据」，
        慢速吐字的总耗时仍可能远超 120s，所以这里用看门狗线程卡总时长。
        timeout_sec 可由整本预算收紧；不传时仍用层配置。
        """
        url = layer.base_url.rstrip("/")
        if not url.endswith("/chat/completions"):
            # 兼容写法差异：base_url 给到 /v1 根或完整端点都可以
            url = url + "/chat/completions"
        payload = {
            "model": layer.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": layer.temperature,
            "max_tokens": layer.max_tokens,
        }
        if layer.reasoning_effort:
            payload["reasoning_effort"] = layer.reasoning_effort
        headers = {
            "Authorization": f"Bearer {layer.api_key}",
            "Content-Type": "application/json",
        }
        timeout_sec = max(_MIN_TIMEOUT_SEC, float(
            timeout_sec if timeout_sec is not None else (layer.timeout_sec or 120.0)))
        box: dict = {}
        done = threading.Event()

        def _worker():
            try:
                box["resp"] = self._session.post(
                    url, json=payload, headers=headers,
                    # connect 10s；read 与硬超时同值，保证后台线程不会无限挂着
                    timeout=(min(10.0, timeout_sec), timeout_sec),
                    proxies={"http": None, "https": None})
            except Exception as exc:
                box["exc"] = exc
            finally:
                done.set()

        threading.Thread(target=_worker, daemon=True, name="llm-http").start()
        if not done.wait(timeout_sec):
            return {"ok": False, "error_type": "timeout",
                    "error": f"单次调用超过 {timeout_sec:g}s 硬超时",
                    "retryable": False, "usage_tokens": None}
        if "exc" in box:
            raise box["exc"]
        resp = box["resp"]
        tokens = None
        if resp.status_code == 200:
            try:
                data = resp.json()
            except Exception:
                data = None
            usage = (data or {}).get("usage") or {}
            tokens = {
                "prompt_tokens": usage.get("prompt_tokens"),
                "completion_tokens": usage.get("completion_tokens"),
                "total_tokens": usage.get("total_tokens"),
            }
            content = ""
            choices = (data or {}).get("choices") or []
            if choices:
                msg = choices[0].get("message") or {}
                content = msg.get("content") or ""
            if not str(content).strip():
                err = classify_llm_error(resp.status_code, "", code_prefix="llm")
                return {"ok": False, "error_type": "empty_response",
                        "error": "LLM 返回 200 但 content 为空", "retryable": False,
                        "usage_tokens": tokens}
            parsed = parse_json_loose(content)
            return {"ok": True, "data": parsed, "usage_tokens": tokens}

        err = classify_llm_error(resp.status_code, resp.text, code_prefix="llm")
        return {"ok": False, "error_type": err["error_type"], "error": err["error"],
                "retryable": err["error_type"] in _RETRYABLE_ERRORS,
                "usage_tokens": tokens}


def load_struct_layers(model_cards_path: str | Path | None = None) -> list[LLMLayer]:
    """加载结构恢复 cascade 层配置。

    优先 model_cards.json 的 struct_cards.layers；卡片里留空的字段（典型：api_key
    —— Key 绝不进 git 跟踪的 model_cards.json）从 .env 的 STRUCT_LLM_* 补齐。
    卡片全空时回落 .env 单层。任何配置缺失/损坏都返回 []（C10），走无层兜底。
    """
    path = Path(model_cards_path) if model_cards_path else PROJECT_ROOT / "model_cards.json"
    env_base = os.getenv("STRUCT_LLM_BASE_URL", "").strip()
    env_key = os.getenv("STRUCT_LLM_API_KEY", "").strip()
    env_model = os.getenv("STRUCT_LLM_MODEL", "").strip()
    layers: list[LLMLayer] = []
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            raw_layers = ((data.get("struct_cards") or {}).get("layers")) or []
            for i, raw in enumerate(raw_layers):
                if not isinstance(raw, dict) or not raw.get("enabled", True):
                    continue
                base = (raw.get("base_url") or "").strip() or env_base
                # Key 优先级：层内显式 key > 层指定的 api_key_env 环境变量 > 全局 STRUCT_LLM_API_KEY
                # （多 provider 级联时各层 Key 不同，全靠一个全局 env 会串门）
                key = ((raw.get("api_key") or "").strip()
                       or os.getenv(raw.get("api_key_env") or "", "").strip()
                       or env_key)
                model = (raw.get("model") or "").strip() or env_model
                if not (base and key and model):
                    continue
                try:
                    # 层级硬超时：默认 120s；长输出模型可在卡片里单独放宽
                    timeout_sec = float(raw.get("timeout_sec") or 120)
                except (TypeError, ValueError):
                    timeout_sec = 120.0
                layers.append(LLMLayer(
                    base_url=base, api_key=key, model=model,
                    temperature=float(raw.get("temperature", 0.0)),
                    max_tokens=int(raw.get("max_tokens", 8192)),
                    timeout_sec=timeout_sec,
                    qpm=int(raw.get("qpm", 30)),
                    max_concurrent=int(raw.get("max_concurrent", 2)),
                    name=raw.get("name") or f"L{i + 1}",
                    reasoning_effort=(raw.get("reasoning_effort") or None),
                ))
    except Exception:
        # 配置损坏不能阻断出书：当作无层处理
        layers = []

    if not layers and env_base and env_key and env_model:
        layers.append(LLMLayer(base_url=env_base, api_key=env_key,
                               model=env_model, name="env"))
    return layers


def struct_signature(layers: list[LLMLayer]) -> str:
    """结构层配置指纹：参与 outline 缓存 key，使换模型/端点后自动重跑。

    只取真正影响 LLM 输出的字段（按层顺序）：base_url / model / temperature /
    reasoning_effort / max_tokens。**绝不含 api_key**（不进缓存文件名、不泄露），
    也不含 name（显示名改动不该让缓存失效）。qpm/max_concurrent 只影响调度、
    不影响输出，同样不入指纹。
    """
    # getattr 容错：测试替身/旧配置可能是 dict 或占位对象（无这些属性）。
    # 真 LLMLayer 走 dataclass 字段；缺字段按空值参与 hash，不影响生产路径。
    payload = [
        {"base_url": getattr(l, "base_url", ""), "model": getattr(l, "model", ""),
         "temperature": getattr(l, "temperature", 0.0),
         "reasoning_effort": getattr(l, "reasoning_effort", None),
         "max_tokens": getattr(l, "max_tokens", 8192)}
        for l in layers
    ]
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
