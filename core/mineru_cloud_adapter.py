"""
MinerU 云 OCR 引擎（文档级）。

与 GLM/VLM 适配器不同，它不是逐页图片引擎：整 PDF 上传云端解析后按页回填
markdown（core/mineru_api.py）。在路由里只能当主引擎（document_level=True，
fallback 链自动跳过它）；run_recognize 检测到 document_level 走文档级分支，
失败页由路由器逐页降级到 paddle/rapid。

接口对齐项目约定：available / take_usage / _push_usage / requires_single_worker
（上传轮询必须串行）。用量按文档记一条（page_num=None, extra.batch_pages=N）。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timedelta
from typing import Dict

from core.engine_lanes import get_window
from core.mineru_api import MinerUApiError, MinerUClient
from core.rate_limiter import RateLimiter

logger = logging.getLogger(__name__)

# classify_llm_error / MinerUApiError 可能产出的全部 error_type。
# 用来校验从 errors 文本解析出的类型是否可信（不在表内的一律按 unknown 处理，
# 不让脏值污染熔断状态机）。
# ★必须与 core/generation/providers.classify_llm_error 的产出对齐：
# 曾漏掉 network_error/endpoint_error/sensitive_content，导致全失败路径把
# 它们改写成 unknown → _mark_failure 命中不了任何分支 → 网络故障零冷却，
# 每本书都白跑一次完整上传往返才失败（2026-10-10 排查）。
_KNOWN_ERROR_TYPES = frozenset({
    "auth_error", "bad_request", "cancelled", "endpoint_error", "internal_error",
    "invalid_response", "missing_api_key", "network_error", "quota_error",
    "rate_limited", "sensitive_content", "server_error", "task_failed",
    "timeout", "unknown", "unknown_mineru_error",
})

# errors 里出现即视为「永久性/该止损」的类型：出现一个就必须熔断或冷却，
# 不能因为「同批另有块成功了」就当没发生（否则额度打满/Key 失效要等到
# 整本全灭才被发现，当天剩下的书本本白跑上传往返）。
# 整本/部分成功路径里、一见就必须立刻熔断/冷却的错误类型。
# timeout 也在列：2026-11-24 云端拥堵 3+ 小时，部分成功的书（如 641 页只挂 1 块）
# 原先不触发任何冷却，下一本照样白扣额度；含超时块同样是「云端病了」的证据。
_STOP_TYPES = ("auth_error", "missing_api_key", "quota_error", "timeout")


def _seconds_until_next_local_midnight() -> float:
    """到次日零点还有多少秒（用于额度打满后的长冷却）。

    MinerU 免费额度按自然日重置，所以额度耗尽只需锁定到当天结束，
    次日应自动恢复云端解析（故这里不能用永久熔断）。
    """
    now = datetime.now()
    tomorrow = (now + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    return (tomorrow - now).total_seconds()


class MinerUCloudEngine:
    """MinerU 云端文档级 OCR。document_level=True → 主引擎只走文档分支。"""

    engine_id = "mineru"

    def __init__(self, api_key=None, model_version="vlm", chunk_pages=190,
                 qpm=30, max_concurrent=2, task_timeout=1200,
                 pending_abort_sec=300.0, cancel_check=None,
                 transient_cooldown_sec=30.0,
                 timeout_cooldown_cap_sec=1800.0,
                 probe_task_timeout_sec=600.0,
                 api_keys=None,
                 account="mineru-main", max_inflight=1):
        # Key 池：显式 api_keys > MINERU_API_KEYS（逗号分隔） > MINERU_API_KEY（单把）。
        # Key 只进 .env，绝不进 git 跟踪文件。
        pool = [k.strip() for k in (api_keys or []) if k and k.strip()]
        if not pool:
            raw = os.getenv("MINERU_API_KEYS", "") or ""
            pool = [k.strip() for k in raw.split(",") if k.strip()]
        if not pool:
            single = (api_key or os.getenv("MINERU_API_KEY") or "").strip()
            pool = [single] if single else []
        self.api_keys = pool
        self.api_key = pool[0] if pool else ""
        self.model_version = model_version or "vlm"
        self.client = MinerUClient(
            api_key=self.api_key,
            api_keys=self.api_keys,
            model_version=self.model_version,
            chunk_pages=chunk_pages,
            task_timeout=task_timeout,
            # pending 阶段硬放弃：排队不会因多等而变快，等满 20 分钟只是把
            # 整个批次钉在同步阻塞上（2026-11-25 实测进程被拖死）
            pending_abort_sec=pending_abort_sec,
            max_concurrent=max_concurrent,
            # 账号级在飞上限（默认 1 = 严格串行）：跨书、跨块、跨线程共用
            # 一把闸，前一个任务下载落盘后才允许下一个上传（core/account_gate.py）
            max_inflight=max_inflight,
            account=account,
            cancel_check=cancel_check,
        )
        # 实际生效的「同一账号同时上传任务数」：容量 1 时块并发也必然是 1
        self.max_inflight = max(1, int(max_inflight or 1))
        self.limiter = RateLimiter(
            qpm=qpm, max_concurrent=min(max_concurrent, self.max_inflight))
        # 瞬时故障（限流/5xx/网络）的冷却时长。
        # ★为什么不能直接用 config 的 ocr.circuit_breaker.*：那三个键控制的是
        # router 的**逐页主引擎**熔断器，而文档级主引擎声明 per_page_supported=False，
        # 逐页路径根本不进熔断状态机 → 那套参数对 MinerU 主引擎全程无效。
        # MinerU 作主引擎时的真实止损就是这里的 _cooldown_until，故必须给它自己的口。
        self.transient_cooldown_sec = max(0.0, float(transient_cooldown_sec))
        # 连续任务超时的指数冷却封顶（秒）：30s 固定冷却对「云端长时间故障」
        # 等于没有止损——2026-11-24 实测云端卡死 3+ 小时，30s 冷却让之后每本书
        # 都白跑一次上传 + 20 分钟轮询（~9 份额度 + 数小时墙钟）。改为
        # 30→60→120→…→封顶，云端持续故障时探测频率被压到每 30 分钟一次。
        self.timeout_cooldown_cap_sec = max(
            1.0, float(timeout_cooldown_cap_sec))
        # 连击 ≥2 后的「探测模式」轮询上限：云端疑似长时间故障时，每次试探
        # 最多等 10 分钟而不是白等满 20 分钟；一次成功即退出探测模式。
        self.probe_task_timeout_sec = max(
            60.0, float(probe_task_timeout_sec))
        self._timeout_streak = 0      # 连续任务超时次数（任何成功清零）
        self._orig_task_timeout = None  # 进探测模式前的轮询上限，退出时还原
        self.requires_single_worker = True  # 上传/轮询/下载全程串行
        self.document_level = True          # run_recognize 走文档级分支
        # 明确声明「没有逐页接口」：路由逐页路径据此直接跳过本引擎。
        # ocr_image 只是占位（恒返回 internal_error），若被逐页循环真调起来，
        # 每页一次假失败会把熔断计数推爆，然后 30s→60s 冷却空转整本（2026-10-10 实测）。
        self.per_page_supported = False
        # 连续非重试失败后的冷却（照 GLM 429 冷却模式，避免硬刷无意义重试）
        self._fatal_error = None
        self._cooldown_until = 0.0
        self._usage_log: list[dict] = []
        self._usage_lock = threading.Lock()
        # 账号级书锁：MinerU 内部块并发同样受在飞上限约束（默认 1 = 串行），
        # 一本书没跑完不允许另一本书进入同一账号窗口。
        self.window = get_window(account, min(max_concurrent, self.max_inflight),
                                 "sliding")

    # ---------- 记账 ----------

    def take_usage(self):
        with self._usage_lock:
            items = self._usage_log
            self._usage_log = []
            return items

    def _push_usage(self, meta: dict):
        with self._usage_lock:
            item = dict(meta)
            item.setdefault("_thread_id", threading.get_ident())
            self._usage_log.append(item)

    # ---------- 引擎接口 ----------

    @property
    def available(self) -> bool:
        if not self.api_key:
            return False
        if self._fatal_error:
            return False
        return time.time() >= self._cooldown_until

    def _error_result(self, error_type: str, error_code: str, error: str) -> Dict:
        return {"text": "", "confidence": 0, "words": [], "error": error,
                "error_type": error_type, "error_code": error_code, "engine": "mineru"}

    def ocr_image(self, image) -> Dict:
        """逐页接口占位：文档级引擎不逐页识别，快速失败让路由器降级。"""
        return self._error_result("internal_error", "mineru_document_level_only",
                                  "MinerU 是文档级引擎，不走逐页 OCR")

    def ocr_document(self, filepath: str, page_nums: list[int],
                     assets_dir: str | None = None) -> Dict:
        """文档级 OCR：上传 PDF（只含需 OCR 的页，≤200/块）→ 按页 markdown。

        返回 {"ok": bool, "pages": {pn: md}, "errors": {pn: 错误}, "engine": "mineru"}。
        pages 里的 md 可能为空串（页无内容），调用方自行过滤。

        assets_dir：图片资产目录（`<output_dir>/assets`，所有书共用的内容寻址库）。
        给了就把云端返回的图片落到 <assets_dir>/images/ 下，页面 md 里留
        `![](images/<sha>.jpg)` 引用；不给则只回文本（图不落盘，交付层会删引用）。
        """
        submission = {"submitted": False, "submission_ids": [],
                      "submission_records": []}
        if not self.available:
            self._push_usage({"engine": "mineru", "model": self.model_version,
                              "stage": "recognize", "elapsed_sec": 0.0,
                              "prompt_tokens": None, "completion_tokens": None,
                              "total_tokens": None, "status": "error",
                              "error_type": self._unavailable_error_type(),
                              "page_num": None,
                              # 一次 API 都没发（引擎不可用/额度冷却中），
                              # 不该算进「已提交份数」，否则额度显示虚高。
                              "extra": {"reason": "engine_unavailable",
                                        "chunks": 0}})
            return {"ok": False, "pages": {}, "errors": {}, "engine": "mineru",
                    **submission}

        t0 = time.time()
        self.limiter.acquire()
        try:
            with self.window.book():
                self.client.submission_ids_this_call = []
                try:
                    pages, errors = self.client.parse_pdf(
                        filepath, page_nums, assets_dir=assets_dir)
                finally:
                    ids = list(self.client.submission_ids_this_call)
                    # 建任务请求已发出（哪怕响应丢了、没拿到 batch_id）也算提交：
                    # 云端此时可能已在解析并扣掉一份额度，再换第二家就是双倍计费
                    attempts = int(getattr(
                        self.client, "submit_attempts_this_call", 0) or 0)
                    records = [dict(r) for r in
                               (getattr(self.client, "submission_records_this_call", None) or [])]
                    submission.update(submitted=bool(ids) or attempts > 0,
                                      submission_ids=ids,
                                      submission_records=records)
            ok = bool(pages)
            elapsed = time.time() - t0
            # 本次实际提交了几份文件（多块/重试都会翻倍）。额度按份计费，
            # 缺这个数会让多块的书在额度显示里被少算。
            chunks = max(1, int(getattr(self.client, "submissions_this_call", 1)))
            if ok:
                # 部分成功也必须止损：只要 errors 里出现额度/鉴权/超时类错误，
                # 就说明该熔断的没熔断——原先只看 ok，止损要等整本全灭才生效。
                stop_types = list(self._stop_types_in(errors))
                for stop_type in stop_types:
                    self._mark_failure(stop_type)
                if "timeout" not in stop_types:
                    # 干净的成功（含无超时块的部分成功）才清零连击；
                    # 含超时块说明云端仍带病，保持连击与探测模式
                    self._exit_probe_mode()
                self._push_usage({"engine": "mineru", "model": self.model_version,
                                  "stage": "recognize", "elapsed_sec": elapsed,
                                  "prompt_tokens": None, "completion_tokens": None,
                                  "total_tokens": None, "status": "ok",
                                  "error_type": None, "page_num": None,
                                  "extra": {"batch_pages": len(page_nums),
                                            "chunks": chunks,
                                            "ok_pages": len(pages),
                                            "error_pages": len(errors)}})
            else:
                # 全失败：取第一条错误的类型。parse_pdf 保证 errors 的值以
                # "<error_type>: " 开头（消息本身可能含冒号，故不能 split(":")[0]——
                # 那样 "上传失败 HTTP 429: x" 会切成 "上传失败 HTTP 429" 而漏判限流）。
                first = next(iter(errors.values()), "") or ""
                etype = first.split(":", 1)[0].strip() if first else "unknown"
                if etype not in _KNOWN_ERROR_TYPES:
                    logger.warning("MinerU 错误类型未识别 %r（原文: %s），按 unknown 处理",
                                   etype, first[:120])
                    etype = "unknown"
                self._mark_failure(etype)
                self._push_usage({"engine": "mineru", "model": self.model_version,
                                  "stage": "recognize", "elapsed_sec": elapsed,
                                  "prompt_tokens": None, "completion_tokens": None,
                                  "total_tokens": None, "status": "error",
                                  "error_type": etype, "page_num": None,
                                  "extra": {"batch_pages": len(page_nums),
                                            "chunks": chunks,
                                            "ok_pages": 0,
                                            "error_pages": len(errors)}})
            return {"ok": ok, "pages": pages, "errors": errors, "engine": "mineru",
                    **submission}
        except MinerUApiError as e:
            elapsed = time.time() - t0
            self._mark_failure(e.error_type)
            self._push_usage({"engine": "mineru", "model": self.model_version,
                              "stage": "recognize", "elapsed_sec": elapsed,
                              "prompt_tokens": None, "completion_tokens": None,
                              "total_tokens": None, "status": "error",
                              "error_type": e.error_type, "page_num": None,
                              "extra": {"batch_pages": len(page_nums), "ok_pages": 0}})
            return {"ok": False, "pages": {}, "errors": {}, "engine": "mineru",
                    "error": str(e), "error_type": e.error_type, **submission}
        except Exception as e:
            elapsed = time.time() - t0
            logger.exception("MinerU 文档 OCR 异常")
            self._push_usage({"engine": "mineru", "model": self.model_version,
                              "stage": "recognize", "elapsed_sec": elapsed,
                              "prompt_tokens": None, "completion_tokens": None,
                              "total_tokens": None, "status": "error",
                              "error_type": "internal_error", "page_num": None,
                              "extra": {"exception": type(e).__name__}})
            return {"ok": False, "pages": {}, "errors": {}, "engine": "mineru",
                    "error": str(e), "error_type": "internal_error", **submission}
        finally:
            self.limiter.release()

    def set_submission_sink(self, sink) -> None:
        """注入提交账本回调（主流程用：发请求前落库，进程被杀也不丢记录）。"""
        if self.client is not None:
            self.client.submission_sink = sink

    def recover_document_submission(self, submission_id: str, page_nums: list[int],
                                    assets_dir: str | None = None) -> Dict:
        """取回已提交任务的结果（重启恢复：不上传、不新增计费）。

        失败不改变引擎健康状态（不走 _mark_failure）：恢复是旁路补偿，
        一条早就死掉的任务不该把引擎打进冷却，害得本书后面的页也走不了云端。
        """
        try:
            pages = self.client.fetch_submission(submission_id, list(page_nums),
                                                 assets_dir=assets_dir)
            return {"ok": bool(pages), "pages": pages, "errors": {},
                    "engine": "mineru"}
        except MinerUApiError as e:
            return {"ok": False, "pages": {}, "errors": {}, "engine": "mineru",
                    "error": str(e), "error_type": e.error_type}
        except Exception as e:  # noqa: BLE001 — 恢复失败只降级为「拿不到」
            logger.warning("MinerU 恢复取回异常 %s: %s", submission_id, e)
            return {"ok": False, "pages": {}, "errors": {}, "engine": "mineru",
                    "error": str(e), "error_type": "internal_error"}

    def _enter_probe_mode(self):
        """连击 ≥2 后缩短轮询上限（探测模式）：云端疑似长时间故障时，把每次
        试探的代价从「白等满整段 task_timeout」降到 probe_task_timeout_sec。
        云端恢复后第一次成功会经 _exit_probe_mode 还原。"""
        if self._timeout_streak < 2 or self.client is None:
            return
        if self._orig_task_timeout is None:
            self._orig_task_timeout = float(
                getattr(self.client, "task_timeout", 0) or 0)
        if (self._orig_task_timeout
                and self._orig_task_timeout > self.probe_task_timeout_sec):
            self.client.task_timeout = self.probe_task_timeout_sec

    def _exit_probe_mode(self):
        """一次干净的云端成功 = 云端已恢复：清零连击、还原轮询上限。"""
        if self.client is not None and self._orig_task_timeout:
            self.client.task_timeout = self._orig_task_timeout
        self._orig_task_timeout = None
        self._timeout_streak = 0

    def _stop_types_in(self, errors: Dict[int, str]):
        """errors 里出现的、需要立刻熔断/冷却的错误类型（去重、保序）。

        errors 的值形如 "<error_type>: <消息>"，取前缀即可——消息本身可能含冒号。
        """
        seen = []
        for raw in (errors or {}).values():
            etype = (raw or "").split(":", 1)[0].strip()
            if etype in _STOP_TYPES and etype not in seen:
                seen.append(etype)
                yield etype

    def _unavailable_error_type(self) -> str:
        """引擎不可用时的错误分类——别把「冷却/额度」说成「没配 Key」。

        旧口径 ``self._fatal_error or "missing_api_key"`` 会把 60s 冷却、额度
        冷却、临时不可用全报成缺 Key，上层据此标 permanent=True，用户按
        「Key 没配」排查方向完全错。cooldown 不在永久错误集合里，会按瞬时
        错误处理（等一会儿重试），这才是冷却的语义。
        """
        if self._fatal_error:
            return self._fatal_error
        if not self._api_key_present():
            return "missing_api_key"
        return "cooldown"

    def _api_key_present(self) -> bool:
        return bool(getattr(self, "token", None) or getattr(self, "api_key", None))

    def _mark_failure(self, error_type: str):
        if error_type in ("auth_error", "missing_api_key"):
            self._fatal_error = error_type
        elif error_type == "quota_error":
            # 额度打满（每日 5000 份文件用完）。不能置 _fatal_error：额度按自然日
            # 重置，永久停摆会让次日也不再走云端。改为长冷却到「次日零点」，
            # 当天剩余书籍直接走本地逐页链，不再白跑上传往返。
            # 注意 _cooldown_until 存的是**绝对时间戳**（对照 available 的
            # `time.time() >= self._cooldown_until`），故要把相对秒数加上当前时间
            self._cooldown_until = max(
                self._cooldown_until,
                time.time() + _seconds_until_next_local_midnight())
            logger.warning(
                "MinerU 额度已用尽（%s），暂停云端解析至次日零点，"
                "当天剩余页改走本地逐页链", error_type)
        elif error_type in ("rate_limited", "server_error", "network_error",
                            "timeout", "endpoint_error"):
            if error_type == "timeout":
                self._timeout_streak += 1
                # 一次任务超时本身就值 20 分钟墙钟：紧接着只冷却 30s，等于让
                # 下一本书立刻再白等一轮（2026-11-25 云端整夜 pending，30 本书
                # 会为此白烧近 10 小时）。首次超时的冷却至少按「探测轮询上限」
                # 计，之后指数退避到 timeout_cooldown_cap_sec。
                base = max(self.transient_cooldown_sec, self.probe_task_timeout_sec)
                cooldown = min(
                    base * (2 ** (self._timeout_streak - 1)),
                    self.timeout_cooldown_cap_sec)
                self._cooldown_until = time.time() + cooldown
                logger.warning(
                    "MinerU 连续第 %d 次任务超时，云端解析冷却 %.0f 秒"
                    "（本书其余页转本地逐页链）", self._timeout_streak, cooldown)
                self._enter_probe_mode()
            else:
                self._cooldown_until = time.time() + self.transient_cooldown_sec
        elif error_type == "cancelled":
            pass  # 用户主动中断，不是故障：既不冷却也不永久停摆
        else:
            # 兜底：未预期的类型（旧代码直接落这里 → 什么也不做，
            # 等于「每本书都白跑一次完整上传往返才失败」）。
            # 结构性问题（bad_request/invalid_response/task_failed）不该冷却
            # ——冷却只会把「这本书过不了」误读成「引擎坏了」，连累后面的书；
            # 但至少要留痕，不能静默。
            logger.warning("MinerU 未预期的错误类型 %r，暂不冷却；"
                           "如为基础设施故障请补进 _mark_failure 分支", error_type)
