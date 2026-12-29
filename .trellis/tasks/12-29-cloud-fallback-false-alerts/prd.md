# 修复云端补漏假重试与降级误报

## Goal

消除 2026-12-29 詹姆逊 14 卷实跑中暴露的三类「假失败」体验与空转浪费：中间页已被本地兜底全部救回，但过程出现串行假重试（约 4 分钟/本）、`失败 199` 误导日志，以及兜底 SoMark 报 `1131` 后触发的「主引擎需要你处理」桌面通知与整日锁死。

## Background（实测依据）

- 14 本最终 DB 全部 `done`、页完整性 100%，4 个 `usage_runs` 均 `ok`。
- SoMark `/usage`（2026-12-29 22:20 实测）：`remaining_free_pages_today=37`、`remaining_free_pages_this_month=37`、`remaining_paid_pages=4`。`code=1131` 是「剩余免费额度不足以解析这一整篇/块」，不是今日剩余为 0，且受月度 2000 页上限约束（非次日零点恢复）。
- 云知声 3 个 100 页任务服务端 `status=Failed`，实时只读查 `GET /tasks/{id}` 仅回 `base_resp{status_code:0,status_msg:"success"}`，无原因字段；日志按 80 字截断后只剩 `status_msg": "`。
- 主引擎（`auto`/文档级）+ SoMark `early_document_fallbacks` 下，router 在 `_delay_local_chain=True` 时返回 `document_fallback_needed`、`local_chain_failed=False`、`early_document_fallback_needed=True`；早期文档补漏 `_try_document_chain` 已试过 SoMark 后，主流程仍把这些剩余页放进串行逐页池（`requires_single_worker=True` → 1 worker），每页重试 3 次空转并写临时 `error` 页、`retry_count=2`。

## Requirements

1. **消除逐页结构性空转重试**：当 `ocr_image` 返回 `document_fallback_needed` 且 `local_chain_failed=False`（本地链未跑，只是被暂缓）时，`_ocr_worker` 不得再做 0.5s sleep 的无意义重试、不得 `increment_page_retry`：
   - 若仍有尚未尝试且可用的前置文档替代（early doc）引擎 → 立即断出该页（不进重试循环），交由后续整批文档救援（2.7）统一处理；
   - 若前置文档替代本轮已试过（或不可用）→ 直接在当前页调用本地补漏 `ocr_fallback_only` 拿真实本地识别结果；成功页直接写 `done`（不误记 `error`、不虚增 `retry_count`、不刷逐页 `_fb` WARNING）；本地补漏也失败再进既有 `_blank_terminal_judge` 与后续补漏。
   - 进度心跳中的「当前引擎」反映刚处理该页的引擎，不再长期停留在上一次成功引擎（如 `unisound` / `blank_skip`）。
2. **SoMark `1131` 按「本块超出剩余免费页数」处理，不误锁全天**：
   - 新增免费 `POST /usage` 查询客户端方法与引擎侧可用免费页数估算（取 `remaining_free_pages_today` 与 `remaining_free_pages_this_month` 中存在的较小值）。
   - 提交前先查预算：预算为 0 → 不上传，按真额度耗尽走午夜冷却与准确文案（区分今日/本月上限）；预算 >0 但小于当前块页数 → 把本块切小到预算页数上传，未上传的其余页标非永久前缀 `quota_partial_skip`（不触发永久降级判定、不记假失败告警），交后续兜底；每成功一块扣减本地预算。
   - 若远端仍返回 `1131`：复查 `/usage`；预算 >0 → **不做午夜锁死**（只给短冷却防并发连撞，本块页标 `quota_partial_skip`，继续按预算处理后续块）；预算 =0 → 午夜锁死；预算未知（`/usage` 失败）→ 只冷却 300s 而非锁到零点，本块剩余页交后续兜底，并打明确 WARNING。
   - `1108`/`1123` 等其他 `quota_error` 维持原有午夜冷却语义；`_classify` 对 1131 仍返回 `quota_error`（不新增 `error_type` 枚举）。
3. **降级事件与日志分级收口**：
   - `_document_ocr_pages` / `_apply_document_pages` 增加 `notify_degrade: bool = True`；主引擎直调（2.5 步 `ocr.primary`）保持 `True`，所有兜底链调用（`_try_document_chain`、`_rescue_with_document_fallback`、2.6 分支兜底 `_apply_document_pages`）传 `False` —— 兜底引擎失败/额度不足不再写 DB `WARN 云端解析降级`，也不再发 `ocr_degraded` 事件。
   - GUI `ocr_degraded` 文案改为准确口径（`permanent=True` 提示主云端 Key/额度受限但兜底仍在补漏、页数齐全一般无需重跑）。
   - 日志降噪：「续跑只上传未完成页」改 INFO（与紧随的 `db.add_log(..., "INFO")` 对齐）；「主引擎未出结果改试兜底」改为 INFO 且如实写「文档级主引擎后剩余 X 页，交云端兜底 Y 补漏」；兜底页号大列表不整串刷 WARNING；页错误仅含 `empty`/`empty_result`/`quota_partial_skip` 时按 INFO 报「未出页（转后续兜底）」，不混同硬失败。
   - 云知声轮询失败消息不再拼截断的 `base_resp` JSON 开头：保留 `任务失败 status=...` 前缀，追加可读 `error/message/status_msg`（若仅有 `status_msg=success` 或空则写「云端未返回失败原因」）。
4. **同步契约文档与测试**：更新旧测试 `test_code_1131_takes_engine_out_for_day`、补充新回归测试；同步 `.trellis/spec/backend/runtime-regression-contracts.md`、`docs/CONTEXT_PITFALLS.md`（坑点 94 增补 12-29 修正说明）、`CONTEXT.md`（状态块 + SoMark/路由描述，总长 ≤300 行）。不改动 config.yaml 引擎顺序，不改用户的 `model_cards.json` 未提交改动。

## Acceptance Criteria

- [ ] 构造「文档级主引擎缺页 + SoMark 兜底返回 quota_error/partial_skip + Xiaomi 本地补漏成功」的离线端到端测试：所有非空白页最终 `done` 且引擎为本地兜底引擎、`retry_count` 不因结构性暂缓增加、`ocr_degraded` 事件数为 0、DB 无 `云端解析降级` WARN，且单页 `ocr_image` 无多次空转调用。
- [ ] SoMark `/usage` 预算切片测试：剩余 37 页请求 201 页只上传 37 页、其余页为 `quota_partial_skip` 且引擎不被午夜锁死；运行中 1131 且复查预算 >0 不锁到零点；复查预算 =0 锁到零点且文案明确；`/usage` 查询失败走 300s 冷却而非午夜锁死。`1108` 与 `_mark_failure("quota_error")` 旧契约仍通过。
- [ ] 主引擎本身永久失败仍发 `ocr_degraded(permanent=True)`（既有测试不回归）；兜底链失败不发 `ocr_degraded`；页错误只有 `empty`/`quota_partial_skip` 时不打 `部分页失败` WARNING。
- [ ] 云知声 `status=failed` 且服务端仅回 `status_msg=success` 时错误串含 `任务失败 status=failed（云端未返回失败原因）`，无半截 JSON。
- [ ] 定向测试 + 全量验证通过；分逻辑单元当场 commit（不 push）；无明文 Key 混入提交，`model_cards.json` 用户改动不进提交。

## Out of Scope

- 不改 `config.yaml` 的 `lane_order`/`fallback_order`（代码修好 1131 后 SoMark 可安全保留作补漏）。
- 不做云端账本 `resolve_done_file_submissions` 状态机重构、不清理历史 `unknown`/`resolved` 行（仅记录现象）。
- 不重跑/改动詹姆逊 14 本成品与 DB（外部精修稿保持原样）。
