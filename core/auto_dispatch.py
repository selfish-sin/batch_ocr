"""自动分发引擎（书级）：不选具体引擎，按书自动决定交给哪家云端文档级引擎。

**它是编排层，不是某家引擎的「自动模式」**：
- 具体适配器（MinerU / Paddle 云）只知道自己的 Key、额度冷却与上传窗口，
  不知道另一家的状态；引擎之间怎么排、什么时候换人，只有编排层能判断。
- 逐页兜底不在这里重写：AutoDispatchEngine 声明 ``per_page_supported=False``，
  逐页路径由 OCREngineRouter 的本地链（xiaomi → paddleocr → rapid-ocr）接管，
  质量门、熔断、记账全部沿用既有实现。

分发规则（书级，依据见 CONTEXT「云端文档级引擎策略」）：

1. **候选只有云端文档级引擎**（整本上传、按页回填）。逐页引擎不进书级选型：
   每页 2~3 秒，几百页的书慢一个数量级，且版面要自己拼。
2. **顺序默认 paddle-cloud → mineru**：
   - Paddle 云按**页**计费（20,000 页/天），实测 0.87 秒/页、有页级进度、
     无 pending 卡死史，适合当第一顺位；
   - MinerU 按**份**计费（5,000 份/天），表格质量最好，但 2026-11-24 出现过
     整夜 pending（上传成功、state 恒 pending）且没有取消端点，排第二。
3. **不可用/冷却中/额度用尽直接跳过**：各引擎自己维护 ``available`` 与
   ``cooldown_until``（quota 冷却到次日零点），编排层不复制这套状态机。
4. **只有「0 产出」才换下一家**：整本重传第二家 = 双倍计费，部分成功
   （有页回来、少数页缺）绝不换人——缺口页交本地逐页链最便宜。
5. **用户取消不换人**：``cancelled`` 直接返回，避免继续提交云端任务。
6. 全部失败返回空 ``pages``，让 run_recognize 的逐页循环接管（不静默丢页）。

线程安全：文档级引擎本身要求书级串行（``requires_single_worker=True``），
本类只记录 ``last_engine_id`` 供上层展示，不做并发保护。
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


class AutoDispatchEngine:
    """把一本书分派给第一个「可用且有产出」的云端文档级引擎。"""

    engine_id = "auto"
    display_name = "自动分发（云端主导）"
    # run_recognize 见状走文档级分支（整本上传、按页回填）
    document_level = True
    # 逐页路径跳过本引擎：那是 OCREngineRouter 的本地链职责，
    # 在编排层重写一遍质量门/熔断只会分叉出第二套语义。
    per_page_supported = False
    requires_single_worker = True

    def __init__(self, document_engines: Optional[List[Tuple[str, Any]]] = None):
        self._docs: List[Tuple[str, Any]] = [
            (str(eid), eng) for eid, eng in (document_engines or [])
            if eng is not None
        ]
        self._last_engine_id = ""

    # ---------- 状态 ----------

    @property
    def document_engines(self) -> List[Tuple[str, Any]]:
        """候选文档级引擎（按优先级），供日志/诊断展示。"""
        return list(self._docs)

    @property
    def has_backend(self) -> bool:
        return bool(self._docs)

    @property
    def last_engine_id(self) -> str:
        """上一本书实际使用的引擎名（真实引擎，不是 auto）；空串 = 没拿到页。"""
        return self._last_engine_id

    def _preferred(self) -> Tuple[str, Any] | Tuple[str, None]:
        """首选候选：第一个可用的；全不可用时给第一个（供展示/口径估算）。"""
        for eid, eng in self._docs:
            if not self._idle_reason(eng):
                return eid, eng
        if self._docs:
            return self._docs[0]
        return "", None

    @property
    def active_engine_id(self) -> str:
        """对外展示/记账用的引擎名：已选过用真实名，否则用首选名。

        `_document_ocr_pages` 的续跑提示、状态行、日志都读它——直接读 `engine_id`
        会得到 "auto"，把 Paddle 的按页计费讲成 MinerU 的按份计费。
        """
        if self._last_engine_id:
            return self._last_engine_id
        eid, _ = self._preferred()
        return eid or self.engine_id

    @property
    def client(self) -> Any:
        """首选后端的客户端（上层读 chunk_pages 等口径参数）。"""
        _, eng = self._preferred()
        return getattr(eng, "client", None) if eng is not None else None

    @property
    def chunk_pages(self) -> int:
        """首选后端的单文件切块页数（Paddle 100 / MinerU 190）。"""
        try:
            return int(getattr(self.client, "chunk_pages", 0) or 0)
        except (TypeError, ValueError):
            return 0

    @property
    def billing(self) -> str:
        """计费口径：paddle-cloud 按页（pages），其余文档级按份（chunks）。"""
        return "pages" if self.active_engine_id == "paddle-cloud" else "chunks"

    @property
    def available(self) -> bool:
        """至少有一家候选可用（未冷却、有 Key）。逐页链另由 router 判定。"""
        return any(not self._idle_reason(eng) for _, eng in self._docs)

    @property
    def cooldown_until(self) -> float:
        """所有候选都不可用时的最晚恢复时间戳（仅供展示/等待，不参与选型）。"""
        untils = [
            float(getattr(eng, "_cooldown_until", 0.0) or 0.0)
            for _, eng in self._docs
        ]
        return max(untils) if untils else 0.0

    def describe(self) -> str:
        order = " → ".join(eid for eid, _ in self._docs) or "（无云端文档级引擎）"
        return f"{self.display_name}: {order}"

    @staticmethod
    def _idle_reason(engine: Any) -> str:
        if not callable(getattr(engine, "ocr_document", None)):
            return "no_document_api"
        if not getattr(engine, "available", False):
            return "unavailable"
        return ""

    @staticmethod
    def _error_type_of(res: Dict[str, Any]) -> str:
        """错误类型：优先 res.error_type，其次 errors 第一条的前缀。"""
        etype = str(res.get("error_type") or "").split(":", 1)[0].strip()
        if etype:
            return etype
        first = next(iter((res.get("errors") or {}).values()), "")
        return str(first or "").split(":", 1)[0].strip()

    # ---------- 引擎接口 ----------

    def ocr_image(self, image: Any) -> Dict[str, Any]:
        """占位：本引擎只做书级分派，逐页识别由 router 的本地链负责。"""
        return {
            "text": "",
            "confidence": 0,
            "words": [],
            "engine": self.engine_id,
            "error": "auto_dispatch_document_level_only",
            "error_type": "document_level_only",
        }

    def set_submission_sink(self, sink: Any) -> None:
        """把提交账本回调转发给候选引擎（auto 是编排层，自己不发请求）。

        不转发的话，auto 卡下提交的任务只有内存记录：进程被杀就再也找不到
        远端任务 ID，重跑只能重传（双倍计费）。
        """
        for _, engine in self._docs:
            setter = getattr(engine, "set_submission_sink", None)
            if not callable(setter):
                continue
            try:
                setter(sink)
            except Exception as exc:  # noqa: BLE001 — 记账旁路
                logger.warning("自动分发：%s 注入提交账本失败: %s", engine, exc)

    def ocr_document(self, filepath: str, page_nums: list[int],
                     assets_dir: Optional[str] = None) -> Dict[str, Any]:
        """按顺序把本书交给云端文档级引擎；0 产出才换下一家。

        返回与文档级适配器同形：``{ok, pages, errors, engine}``，其中 ``engine``
        是**真实**引擎名（落库/统计不能记成 auto）。全部失败时 pages 为空、
        errors 为空（缺页统计交给上层按「未返回」口径讲），逐页链接管。
        """
        wanted = sorted({int(p) for p in (page_nums or [])})
        if not wanted:
            return {"ok": True, "pages": {}, "errors": {}, "engine": self.engine_id}

        tried: List[str] = []
        last_error_type = ""
        for eid, engine in self._docs:
            idle = self._idle_reason(engine)
            if idle:
                logger.info("自动分发：跳过 %s（%s）", eid, idle)
                continue
            logger.info("自动分发：本书 %d 页 → %s（%s）", len(wanted), eid, filepath)
            try:
                res = engine.ocr_document(filepath, wanted, assets_dir=assets_dir) or {}
            except Exception as exc:  # noqa: BLE001 — 单家异常不连坐，换下一家
                logger.error("自动分发：%s 异常，改用下一家: %s", eid, exc, exc_info=True)
                res = {"ok": False, "pages": {}, "errors": {}, "engine": eid,
                       "error": str(exc), "error_type": "internal_error"}
            pages = res.get("pages") or {}
            etype = self._error_type_of(res)
            last_error_type = etype or last_error_type
            if pages:
                # 部分成功也交给它：再传第二家 = 整本双倍计费，缺口页走本地链更便宜
                self._last_engine_id = eid
                res["engine"] = eid
                if tried:
                    logger.warning("自动分发：%s 未产出，已由 %s 接手", "/".join(tried), eid)
                return res
            if etype == "cancelled":
                logger.info("自动分发：用户已取消（%s），不再尝试其他引擎", eid)
                self._last_engine_id = ""
                res["engine"] = eid
                return res
            raw_submission_ids = res.get("submission_ids")
            if isinstance(raw_submission_ids, (list, tuple, set)):
                submission_ids = list(raw_submission_ids)
            else:
                submission_ids = [raw_submission_ids] if raw_submission_ids else []
            if res.get("submitted") is True or submission_ids:
                self._last_engine_id = ""
                res.update(ok=False, engine=eid, submitted=True,
                           submission_ids=submission_ids,
                           submission_state="submitted_result_unknown")
                logger.warning("自动分发：%s 已提交但结果未取得，停止自动换家，避免重复计费", eid)
                return res
            tried.append(eid)
            logger.warning("自动分发：%s 未产出任何页（%s），尝试下一家",
                           eid, etype or "empty")

        self._last_engine_id = ""
        detail = "all_unavailable" if not tried else f"no_pages:{last_error_type or 'unknown'}"
        if self._docs:
            logger.warning("自动分发：本书未拿到任何页（%s），缺页交本地逐页链", detail)
        return {
            "ok": False,
            "pages": {},
            "errors": {},
            "engine": self.engine_id,
            "error": f"auto_dispatch_exhausted: {detail}",
            "error_type": last_error_type or "unknown",
            "tried": tried,
        }

    # ---------- 记账 ----------

    def take_usage(self) -> List[Dict[str, Any]]:
        """聚合候选引擎的用量：它们不在 router 的 document_fallbacks 里，
        唯一的 drain 出口就是这里（否则云端用量永远落不了账）。"""
        items: List[Dict[str, Any]] = []
        for eid, engine in self._docs:
            take = getattr(engine, "take_usage", None)
            if not callable(take):
                continue
            try:
                items.extend(take() or [])
            except Exception as exc:  # noqa: BLE001 — 记账失败不影响识别
                logger.warning("自动分发：取 %s 用量失败（不影响识别）: %s", eid, exc)
        return items
