# 生成阶段吞吐优化与结构分析时间预算

## Goal

降低“文档生成”阶段拖慢整批的速度：单本生成必须有总时间预算，到点按现有降级路径出书；多本生成可并发，但不放大 LLM 端点 QPM；结构层出现永久/额度类错误时进程内冷却，避免后续书本反复撞同一错误；生成队列排队数对用户可见。

本任务由用户在 2026-12-05 明确要求建立 Trellis 任务并授权“全做全做”“注意复查复核，一定要更改正确啊”。风险等级 **L**，用户已确认。

## Background / Confirmed Facts

- 识别与生成本来就没有“全识别完才生成”的阶段 barrier：`main.py:2649-2656` 在识别后投递 `output_pool.submit(run_output, ...)` 并 `break`，识别 lane 立即领下一本。
- 生成队列实际串行：`main.py:4322` 与 `main.py:4342` 均构造 `OutputPool(1)`；`core/engine_lanes.py:352-364` 的 `OutputPool` 用 `ThreadPoolExecutor(max_workers=1)`，且不暴露排队数。
- 今日慢书证据：`理论思维的前提批判` 结构分析 06:11:27→06:28:43（约 17m16s），期间 10 次 LLM 调用、7 次失败（`empty_response` / `quota_error` / `network_error`），最终 `glm_headings` 降级；后续多本等待 15~26 分钟才开始生成。
- `LLMCascade` 每本新建：`core/generation/pipeline.py:251-255`；其 `RateLimiter` 在 `core/generation/providers.py:188-191` 每本一份。直接提高生成并发会把 QPM/并发上限按书本数放大。
- `RateLimiter` 当前实现位于 `core/rate_limiter.py:10-44`，按实例持有 `_last_call` / `_semaphore`；被 OCR 适配器和结构层共用，改结构层时必须保持其他调用方行为不变。
- 单层 120s 硬超时与 `llm_layer` start/ok/timeout/fail/skip 事件已实现并提交（`4524726`）；本任务在其之上增加“整本预算”和“层冷却”，不得回退该能力。
- 外部 Key/端点有重合：`judge_cards` 中 `jev-judge` 与 `page-review` 可能和结构层 L1/L4 使用同一 base_url+model，因此共享限流键必须按 `base_url+model` 汇总，而不是按功能名。
- 结构层错误分类已由 `core/generation/providers.py::classify_llm_error` 统一，错误类型含 `quota_error` / `auth_error` / `missing_api_key` / `network_error` 等。

## Requirements

### R1 — P0：单本生成时间预算

- `pipeline.generate` 增加整本生成预算，默认 **300 秒**；预算可配置，设为 `<=0` 表示关闭。
- 预算从单本 `generate()` 开始计时，贯穿 ④ 结构恢复的全部重试与层降级；预算耗尽后不再发起新的 LLM 请求，按现有 `llm_degraded` 路径出书（GLM 标题或整本一章）。
- 若预算在请求进行中耗尽，当前请求仍受既有单层硬超时约束；下一轮/下一层立即看到预算耗尽并跳过，不再追加请求。
- 预算事件必须进入 `[EVENT]` 日志：开始报预算秒数，耗尽报已用秒数、限制秒数、降级原因。
- 报告需记录本轮预算消耗与是否耗尽；缓存命中、未配置结构层、显式 `structure=none` 不触发预算耗尽事件。

### R2 — P1：生成并发默认 2 且 LLM 共享限流

- `batch.output_workers` 默认 **2**，`main.py` 两处 `OutputPool(1)` 改为读取该配置；仍可由用户调回 1。
- 生成并发只作用于 `OutputPool`，不得改变识别 lane、云端账号闸门、SoMark/MinerU 上传窗口等行为。
- `LLMCascade` 的 `RateLimiter` 改为进程级共享注册表，键为 `base_url + model`；同一端点同一模型的多本书共用 QPM 与并发槽位。
- 同键但不同 `qpm` / `max_concurrent` 时采用更保守值（较小 QPM、较小并发），防止配置漂移放大限流。
- 注册表不得把 `api_key` 放进日志、缓存文件名或事件字段。

### R3 — P2：结构层错误冷却

- 对 `quota_error` / `auth_error` / `missing_api_key` 三类错误加进程级冷却，默认 **1800 秒（30 分钟）**，可配置。
- 冷却键按 `base_url + model`；额外纳入“是否配置 Key”参与冷却键，避免用户补上 Key 后仍被旧冷却挡住。
- 冷却中的层必须跳过网络请求，发 `llm_layer` skip 事件，说明错误类型与剩余冷却秒数；所有层都不可用时按现有降级路径出书。
- 冷却不得吞掉错误：仍写 usage、仍记 `llm_calls`，仍让 pipeline 走 `llm_degraded`。
- 非这三类错误（如 `network_error`、`timeout`、`json_parse_error`）不加层冷却，维持既有层内重试/层间降级语义。

### R4 — P3：生成队列可观测

- `OutputPool` 暴露线程安全的 `pending` 计数：提交时 +1，任务完成（含异常）后 -1。`shutdown()` 不改变既有等待语义。
- 投递生成任务时打印 `[STATUS]` 与 `[EVENT] output_queue`，带当前排队本数和文件名；GUI 日志能直接看到“排队 N 本”。
- 队列事件只做展示，不改变生成结果、状态机、缓存判断或交付结论。

### R5 — 复核与回归

- 相关测试必须覆盖：预算耗尽降级、预算中超时不重试、共享限流不放大、冷却跳过与过期恢复、OutputPool pending 计数、生成并发配置读取。
- 完成前跑生成定向测试与全量验收；逐条对照本 PRD 验收项，列出未验证项。
- 本任务不 push。

## Acceptance Criteria

- [ ] R1：默认 300s；`tests/generation/` 中有预算耗尽后零新增请求、仍成功出书/降级的断言。
- [ ] R1：`[EVENT] llm_budget` 与 `report` 字段可在日志/报告中看到；`structure=none` 与缓存命中不误报。
- [ ] R2：`batch.output_workers` 默认 2，两个 `OutputPool` 调用点都使用它；显式配置 1 时完全串行。
- [ ] R2：两个 `LLMCascade` 同时打同一 `base_url+model` 时，共享限流生效，不会各自按满 QPM 放行；不同端点互不阻塞。
- [ ] R3：三类错误命中后第二个 cascade 在冷却期跳过同层，不发请求，事件写明剩余秒数；冷却过期后恢复。
- [ ] R3：`network_error` / `timeout` 不写层冷却。
- [ ] R4：`OutputPool.pending` 在提交/完成/异常后计数正确；main 投递生成时日志含排队本数。
- [ ] R5：`python -m pytest tests/generation tests/test_engine_lanes.py tests/test_output_readability.py -q` 通过；`powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify.ps1` 通过或明确记录失败原因。
- [ ] R5：git commit 按逻辑单元落地，未提交 `model_cards.json` 密钥明文；无 push。

## Out of Scope

- 不改 OCR 识别池、lane 数、账号上传窗口、云端提交账本。
- 不修 EPUB `columnspacing=""` / epubcheck RSC-005（另立任务）。
- 不改 Jev 判分、page-review 报告阈值或通知规则。
- 不做 GUI 新增并发旋钮；本轮只通过 `config.yaml` 暴露 `output_workers` / 预算 / 冷却参数。
- 不删除任何文件；不改 `.codebuddy/`。

## Technical Notes

- 修改点：`main.py`（配置默认值与两个 `OutputPool` 调用点、投递事件）、`core/engine_lanes.py`（pending 计数）、`core/generation/pipeline.py`（预算开始与下传）、`core/generation/llm_structure.py`（预算透传与降级原因）、`core/generation/providers.py`（共享限流、层冷却、预算 deadline）、`gui.py`（新事件日志展示）、`config.yaml`（默认配置）。
- 事件协议沿用现有 `{"type":"event", "event": ...}` → `[EVENT]` 行协议与 `gui._handle_event`。
- 回滚点：每个 P0/P1/P2/P3 独立 commit；出现回归优先把对应配置项设为旧值（预算 0 / output_workers 1 / cooldown 0）再排查。
