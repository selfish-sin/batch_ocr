# Design：云端补漏假重试与降级误报收口

## 1. 数据流与问题定位

当前链路（`ocr.primary` 为文档级/`auto`，配 `early_document_fallbacks=[somark]`）：

```
2.5 _apply_document_pages(ocr.primary) → pnums 剩缺口
    → _try_document_chain（尝试 SoMark 等，追加进 _tried_doc / _tried_doc_engines）→ pnums 仍剩缺口
逐页池（main.py:1944 起，ocr_workers=1 因 router/primary requires_single_worker）
    → _ocr_worker → router.ocr_image
        → ocr_router.py:884 _delay_local_chain=True → 不跑 xiaomi，直接回 document_fallback_needed(local_chain_failed=False)
        → main.py:2001-2033 误判为可重试失败 → 每页 3 次 + sleep(0.5)，串行空转 4 分钟，写临时 error 页、retry_count+2
2.7 _rescue_with_document_fallback → SoMark 在 _tried_doc 跳过 → _fallback_rescue_pages(ocr_fallback_only) → Xiaomi 全救回
```

关键矛盾：到逐页池时 SoMark 整批救援**已经发生过了**，router 仍在逐页层面暂缓本地链。修法最小侵入：不改编排顺序，只在 `_ocr_worker` 识别「本地链未跑」的结构性返回并直接调 `ocr_fallback_only`。

## 2. 逐页短路设计（main.py）

在 `_ocr_worker` 计算本轮尚未尝试过且当前可用的前置文档引擎 id 集合（基于闭包 `ocr.early_document_fallbacks` 与共享列表 `_tried_doc` 做快照过滤）：

```python
if res.get("error_type") == "document_fallback_needed" and not res.get("local_chain_failed"):
    untried_early = [
        eid for eid, eng in early_doc_pairs
        if eid and eid not in _tried_doc and getattr(eng, "available", True)
    ]
    fb_fn = getattr(worker_ocr, "ocr_fallback_only", None)
    if untried_early or not callable(fb_fn):
        le = res.get("error") or "early_document_fallback_pending"
        break  # 无 sleep、无 retry 自增；出循环后走 _blank_terminal_judge + failed_images，2.7 整批救援
    fb_res = fb_fn(im)   # 跑真实本地链 xiaomi → rapid（带质量门）
    if fb_res.get("text") and not fb_res.get("error"):
        eng = fb_res.get("engine", "rapid")
        return {"page_num": pn, "text": fb_res["text"], "md_raw": fb_res.get("md_raw", ""),
                "confidence": fb_res.get("confidence", 0), "words": fb_res.get("words", []),
                "engine": eng, "error_msg": None, "ok": True}
    le = fb_res.get("error") or "ocr_failed"
    break  # 本地链内部已走完 xiaomi→rapid，不再外层重复 3 次
```

- 注意放在 `circuit_breaker` / `_PERMANENT_ERROR_TYPES` 判断之前还是之后：放在原有 `document_fallback_needed` 分支内、`local_chain_failed` 分支之后、permanent 判断附近——当 `not local_chain_failed` 且上游是结构性 `document_level_only` 时进入上述短路；若 `primary_error_type` 属于 `_PERMANENT_ERROR_TYPES`（真实主引擎永久错）也无需重试，同样适用。
- 成功返回不设 `fallback_from`（或不经 `_fb` 记 WARNING），与 `_fallback_rescue_pages` 写库口径一致（`error_msg=None`）。`db.increment_processed(fid)` 在主循环成功分支统一执行，不重复调用。
- 进度日志处 `cur_engine = r.get("engine") or used_engine` 用于显示，成功后再更新 `used_engine`，使「当前引擎」不再停留在上一次成功引擎。

## 3. SoMark 免费预算与 1131（core/somark_cloud.py）

- `SoMarkClient.usage() -> dict`：`POST {base_url}/usage`，`data={"api_key": self.api_key}`，`timeout=min(self.request_timeout, 30)`，`proxies=NO_PROXIES`，经 `_raise_for` 后返回 `payload.get("data") or {}`。异常由调用方捕获并记 WARNING。
- `SoMarkEngine._query_free_budget() -> int | None`：
  - 读 `getattr(self.client, "usage", None)`；不存在返回 `None`（兼容旧测试 FakeClient）。
  - 取 `remaining_free_pages_today` / `remaining_free_pages_this_month` 中非 None 可转 int 的值，返回 `max(0, min(vals))`；取不到或抛错（打 WARNING）返回 `None`。
- `ocr_document` 切块循环前先 `budget = self._query_free_budget()`，循环内**先切预算再 `_build_chunk_pdf`**：
  - `budget == 0`：剩余全部块页写 `errors[pn] = "quota_error: SoMark 免费额度剩余 0 页（受今日/本月上限约束）"`，调 `self._mark_failure("quota_error")` 走午夜冷却（带准确日志），`break`；不发上传、不推 `usage_calls`（未消耗 API 调用，不伪造远端 usage）。
  - `0 < budget < len(chunk_pages)`：`skipped = chunk_pages[budget:]` 写 `errors[pn] = f"quota_partial_skip: SoMark 剩余免费约 {budget} 页，本块其余页交后续兜底"`；`chunk_pages = chunk_pages[:budget]`，再走原有 `_build_chunk_pdf` 与 `_parse_one`。
  - 成功块后本地扣减 `budget = max(0, budget - len(chunk_pages))`（上传页数口径，保守防超额）。
- `except SoMarkError as exc` 分支：
  - `exc.error_type == "quota_error"` 且 (`exc.code == 1131` 或消息含 `今日免费额度不足`)：
    - `fresh = self._query_free_budget()`；`budget = fresh if fresh is not None else budget`
    - `budget is not None and budget > 0`：不调 `_mark_failure`；设短冷却 `self._cooldown_until = max(self._cooldown_until, self._now() + 60.0)`（不影响当前 book 循环，防其他并发调用连撞 60s）；当前块页写 `quota_partial_skip: code=1131 ...`；推一条 `usage_calls`（`status="error"`, `error_type="quota_error"`, `extra` 加 `"chunk_budget_skip": True` 以便识别真实远端 1131 而非静默）；`continue` 下一块（下轮开头再按 budget 切/跳过，若 `budget<=0` 走预算 0 分支）。
      - 防死循环细节：若同一块反复 1131 且 `budget` 总不下降 → 当前块页已全部写入 `errors` 后 `idx` 已递增，正常 `while` 索引推进不会原地重试同一块；后续块若再触发也会逐块推进直至 `chunks` 耗尽，有界。
    - `budget == 0`：调 `_mark_failure("quota_error")`，剩余块页写 `quota_error` 并 `break`（沿用现有分支，但补充预算=0 的准确日志，不打误导性的「今日额度已耗尽」而是「今日/本月免费额度剩余 0 页」——基类 `_mark_failure` 日志文本由子类在调用前已说明；基类文本 `今日额度已耗尽，今日不再调用，明日自动恢复` 保留给 1108/直接 `_mark_failure` 旧测试）。
    - `budget is None`（含复查异常）：设短冷却 `self._cooldown_until = max(self._cooldown_until, self._now() + 300.0)`，打 WARNING 明示「未确认整日清零，冷却 300s 而非锁死至零点」；当前块与后续剩余页写 `quota_partial_skip`（`quota_partial_skip` 不在 `_PERMANENT_ERROR_TYPES`），`break`。
  - 其他 `quota_error`（1108/1123）：维持原 `_mark_failure` + `break`。

## 4. 降级事件范围与日志降噪（main.py / gui.py）

- `_document_ocr_pages(..., notify_degrade: bool = True)`、`_apply_document_pages(..., notify_degrade: bool = True)` 透传。
  - 调用点传 `False` 的位置：
    - `_try_document_chain` 内 `_apply_document_pages`（行 1476）
    - 2.6 分支 for `_doc_engine in ocr.document_fallbacks` 的 `_apply_document_pages`（行 1930）
    - `_rescue_with_document_fallback` 内 `_document_ocr_pages`（行 1523）
  - 主引擎调用（2.5 行 1865、以及手动选卡 `ocr.primary`）保持默认 `True`。
  - `degrade = _doc_degrade_reason(...) if notify_degrade else None`。
- 页错误汇总日志（行 1326-1335）：按冒号前缀区分；若所有错误前缀属于 `{"empty", "empty_result", "quota_partial_skip"}` → `logger.info("%s 云端未出 %d 页（空白/剩余额度切片，转后续兜底）: %s", ...)`；否则保留 `logger.warning("%s 部分页失败 %d 页: %s", ...)`。摘要截断长度从 80 提至 120 仅作辅助（Unisound 消息本身已清洗，不会留半截 JSON）。
- `_document_ocr_pages` 行 1239 `续跑` 日志 `logger.warning` → `logger.info`。
- `_try_document_chain` 行 1474 → `logger.info("文档级主引擎后剩余 %d 页，交云端兜底 %s 补漏", len(pnums), eid)`。
- `_rescue_with_document_fallback` 行 1520 → `logger.info("%s：剩余 %d 页 [%s] 交文档级兜底 %s", phase, len(rescue_pages), filename, eid)`（不打印几百个页号）。
- `gui.py` `_handle_event` `ocr_degraded`：
  - 文案更新为准确说明兜底仍在进行；`permanent=True` 标题保留 `主引擎云端额度/Key 受限`，正文改为「主云端引擎本轮报永久限制，缺页正由后续兜底补漏；成品页数齐全一般无需重跑，仍缺页再处理」。`permanent=False` 不弹「主引擎需要你处理」。
  - 不修改 GUI 其他事件/结算逻辑，避免扩大影响面。
- `core/unisound_async_adapter.py` `wait()` 的 `_FAILED_STATES` 分支：
  ```python
  base_code, base_msg = _base_resp(last)
  detail = (last.get("error") or last.get("error_msg") or last.get("message")
            or (last.get("task") or {}).get("error") or "")
  if not detail and base_msg and base_msg.strip().lower() not in ("success", "ok"):
      detail = base_msg
  suffix = f"：{str(detail)[:200]}" if detail else "（云端未返回失败原因）"
  raise UnisoundApiError(classify_task_failure(last), f"任务失败 status={status}{suffix}")
  ```
  保留 `任务失败 status=failed` 前缀；若 `classify_task_failure` 依赖 `_raw` JSON 内容分类（比如 task 内嵌 error 字段），`classify_task_failure(last)` 仍传完整 `last` dict，分类逻辑不受影响。

## 5. 兼容性与回滚

- 不改 DB schema、不改 config 格式、不改 public API 签名必填参数（新增参数均有默认值）。
- 回滚：按 commit `git revert` 即可恢复旧逻辑；旧坑点 94「真无免费额度（剩余 0 / 1108）当日剔除」仍由午夜锁死保证。
