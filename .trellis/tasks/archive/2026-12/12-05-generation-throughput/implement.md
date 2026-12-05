# Implement — 生成阶段吞吐优化与结构分析时间预算

## 0. Start 前检查

- [x] 用户确认 L 级并要求建 Trellis 任务（2026-12-05）。
- [x] `prd.md` / `design.md` / 本文件齐备。
- [x] 已读 `AGENT_WORKFLOW.md`、`CONTEXT.md`、`.trellis/workflow.md`、`.trellis/spec/backend/error-handling.md`、`.trellis/spec/backend/runtime-regression-contracts.md`。
- [x] `codegraph status .` 通过；`codegraph explore` 已确认 `OutputPool` / `LLMCascade` / `RateLimiter` / `recover_structure` / `run_output` 影响面。
- [x] 工作树已收尾：会话前 `model_cards.json` 改动已单独提交 `f7fc2c0`，密钥红线复查无明文 Key。
- [x] 不 push。

## 1. P0 — 整本生成预算（先做，最小闭环）

改动点：
- `core/generation/pipeline.py`：`GenerateOptions` 增 `generation_budget_sec=300.0`、`layer_cooldown_sec=1800.0`；`generate()` 记录开始时间并计算 deadline，构造 `LLMCascade` 时注入。
- `core/generation/providers.py`：`LLMCascade.__init__(..., deadline=None, cooldown_sec=1800.0)`；`_post_chat(..., timeout_sec=None)` 用剩余预算收紧硬超时；deadline 耗尽发 `llm_budget` 与 `llm_layer(phase="budget")`，返回 `generation_budget_exceeded`。
- `gui.py`：处理 `llm_budget` 与 `llm_layer(phase="budget")` 日志。
- `tests/generation/test_providers.py`：预算已过零请求、预算中超时不重试、事件字段正确。
- `tests/generation/test_structure_visibility.py` 或同目录新增断言：`report["generation_budget"]` 与预算事件口径。

验证：
```bash
python -m pytest tests/generation/test_providers.py tests/generation/test_llm_structure.py tests/generation/test_structure_visibility.py -q
```

提交：`feat(generation): 单本生成 300s 预算并按现有降级路径出书`

复核点：缓存命中、`structure=none`、无结构层三态都不误报预算耗尽。

## 2. P1 — 生成并发 + 共享限流

改动点：
- `config.yaml`：`batch.output_workers: 2`。
- `main.py::_load_config()`：默认 `batch.output_workers=2`；两个 `OutputPool(1)` 改读配置并归一到 `>=1`。
- `core/generation/providers.py`：进程级 `_SHARED_LIMITERS` 注册表，键 `base_url+model`，并发/QPM 取更保守值；`_reset_shared_state()` 供测试清理。
- `tests/generation/test_providers.py`：两个 cascade 同键共享限流；不同端点不互相阻塞；同键不同限额取小值。
- `tests/test_engine_lanes.py` 或 `tests/test_batch_parallel.py`：配置读取与 output_workers=1 串行回归（按现有测试位置选最小改动）。

验证：
```bash
python -m pytest tests/generation/test_providers.py tests/test_engine_lanes.py tests/test_batch_parallel.py -q
```

提交：`feat(generation): 出书并发默认 2 并共享结构 LLM 限流`

复核点：识别 lane 参数、账号闸门、OCR 适配器未改；QPM 不随书本数放大。

## 3. P2 — 结构层错误冷却

改动点：
- `config.yaml` / `main.py::_load_config()`：`generation.structure.layer_cooldown_sec: 1800`。
- `core/generation/providers.py`：进程级 `_LAYER_COOLDOWNS`，键 `base_url+model+has_key`；三类错误写冷却；进入层前冷却跳过并记 usage/skip 事件；`network_error` / `timeout` 不写。
- `tests/generation/test_providers.py`：冷却期零请求、剩余秒数事件、过期恢复、非冷却错误不写表。

验证：
```bash
python -m pytest tests/generation/test_providers.py tests/generation/test_llm_structure.py -q
```

提交：`fix(generation): 结构层额度与鉴权错误进程内冷却 30 分钟`

复核点：冷却不是静默吞错；usage/llm_calls/llm_degraded 仍然可见。

## 4. P3 — 输出队列可观测

改动点：
- `core/engine_lanes.py::OutputPool`：线程安全 `pending`，submit/+1、done/-1、异常回滚。
- `main.py:2649-2656`：提交生成时 `_status(step="排队", pending=...)` 与 `[EVENT] output_queue`。
- `gui.py::_handle_event`：新增 `output_queue` 分支，日志显示排队本数。
- `tests/test_engine_lanes.py`：pending 正常完成/异常/并发计数断言。

验证：
```bash
python -m pytest tests/test_engine_lanes.py tests/generation/test_output_visibility.py -q 2>/dev/null || python -m pytest tests/test_engine_lanes.py -q
```

提交：`feat(generation): 出书队列暴露 pending 并记录排队本数`

复核点：事件只展示，不改状态机、缓存和交付结论。

## 5. 收尾大审查（用户要求“复查复核”）

逐条对照 `prd.md` 验收标准：
- [x] 预算默认 300s、耗尽零新增请求、降级路径可见。
- [x] 并发默认 2、配置 1 可回退、共享限流不放大 QPM。
- [x] 三类错误冷却 30 分钟、跳过事件、过期恢复。
- [x] pending 计数与排队日志正确。
- [x] 无 Key 明文进入 commit。
- [x] 未 push。

命令：
```bash
python -m pytest tests/generation tests/test_engine_lanes.py tests/test_output_readability.py -q
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify.ps1
git diff --stat
git status --short
git diff | python -c "import sys,re; s=sys.stdin.read(); print('SECRET!' if re.search(r'sk-[A-Za-z0-9_-]{10,}', s) else 'no plaintext key')"
```

任务归档时按项目规则同步 `CONTEXT.md`（M/L 强制）与相关 spec 增量；归档 commit 单独提交。

## 6. 失败处理

- 任一逻辑单元验证失败：修到通过；若必须中断，写 `[WIP-FAIL]` 日志与 commit，说明已做/未做边界，不留静默半完成。
- 同根因失败 2 次换策略，禁止第 3 次盲重试。
- 用户未显式批准前禁止 push。
