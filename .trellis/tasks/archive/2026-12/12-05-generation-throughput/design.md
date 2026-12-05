# Design — 生成阶段吞吐优化与结构分析时间预算

## 1. 架构与边界

改动限定在“文档生成/结构分析/队列可观测”三层：

```text
main.run_workflow[_lanes]
  └─ OutputPool(output_workers)                 ← P1 并发、P3 pending
       └─ run_output → pipeline.generate
            └─ GenerateOptions(budget, cooldown) ← P0/P2 配置入口
                 └─ LLMCascade(deadline, cooldown_sec)
                      ├─ process-level RateLimiter registry ← P1
                      ├─ process-level layer cooldown       ← P2
                      └─ _post_chat(timeout_sec=剩余预算)    ← P0
```

不跨入识别 lane、OCR 路由、账号闸门、云端提交账本。`OutputPool` 仍只做本地出书线程池。

## 2. 配置契约

`config.yaml` / `_load_config()` 默认值：

```yaml
batch:
  output_workers: 2              # 1=严格串行；<=0 归一到 1
generation:
  structure:
    budget_sec: 300              # <=0 关闭整本预算
    layer_cooldown_sec: 1800     # 0 关闭层冷却
```

`main._run_output_target` 从 `_load_config()` 读这两个结构参数并传给 `GenerateOptions`。命令行没有新增参数，避免 GUI 子进程参数面扩大；显式 `config.yaml` 即用户配置入口。

## 3. P0 — 整本预算与事件

### 3.1 数据流

1. `pipeline.generate()` 入口记录 `gen_started = time.monotonic()`。
2. `GenerateOptions.generation_budget_sec > 0` 时计算 `deadline = gen_started + budget_sec`，否则 `deadline=None`。
3. ④ 结构阶段构造 `LLMCascade(..., deadline=deadline, cooldown_sec=options.layer_cooldown_sec)`。
4. `LLMCascade.chat_json()`：
   - 调用前已过 deadline → 发一次 `{"event":"llm_budget","phase":"exhausted",...}`，返回 `error_type="generation_budget_exceeded"`，零网络请求。
   - `_chat_layer()` 计算 `remaining = deadline - now`；`remaining <= _MIN_TIMEOUT_SEC` 视为耗尽。
   - 单次请求硬超时改为 `min(layer.timeout_sec, remaining)`；到 deadline 后无论返回成功/失败，本轮不再重试、不再切下一层，统一改写为 `generation_budget_exceeded`。
5. `recover_structure()` 看到 `error_type` 立即返回 `ok=False`（现有逻辑已是这样），pipeline 走既有 `llm_degraded` → `glm_headings|single_chapter`。

### 3.2 事件与报告

- `llm_budget`：`phase="exhausted"`，`budget_sec`、`elapsed_sec`、`limit_sec`（当次剩余预算），`reason="generation_budget_exceeded"`。
- `llm_layer` 新增 `phase="budget"`：表示本层被预算截断；GUI 显示“已到整本生成预算 → 降级出书”。
- `report["generation_budget"] = {"limit_sec": 300, "elapsed_sec": ..., "exhausted": bool}`；只在真正进入 LLM 分支时写。
- 缓存命中 / `structure=none` / 未配置结构层：不发预算事件，不写预算报告。

## 4. P1 — 共享限流与出书并发

### 4.1 共享限流注册表

在 `core/generation/providers.py` 增加模块级注册表：

```python
_SHARED_LIMITERS: dict[tuple[str, str], RateLimiter] = {}
_SHARED_LIMITERS_LOCK = threading.Lock()
```

键：`(layer.base_url.rstrip("/"), layer.model)`。**不含 api_key、name、reasoning_effort**。

创建规则：同键首次按该层 `qpm/max_concurrent` 建 `RateLimiter`；后续同键若给出更保守值，按更保守值重建（取 `min(qpm)`、`min(max_concurrent)`），避免 A 书按 30 QPM、B 书按 120 QPM 导致放大。若已存在实例且新值不更保守，直接复用。测试用 `_reset_shared_state()` 清空注册表和冷却表。

`LLMCascade._limiters[idx]` 改为持有共享实例；其他 `RateLimiter` 调用方（OCR 适配器等）不受影响。

### 4.2 OutputPool

`core/engine_lanes.py::OutputPool`：

- `max_workers` 仍由调用方传入，默认保持 1（兼容直接构造的旧调用）。
- 增加 `self._pending`、`self._lock`；`submit()` 提交前 `+1`，Future 完成后回调 `-1`。若线程池已 shutdown 导致 submit 抛异常，立即回滚计数。
- `pending` 属性返回当前排队/在跑本数（两者都算“未出完”）。
- `shutdown(wait=True)` 语义不变。

`main.py` 两个 `OutputPool(1)` 改为 `OutputPool(_output_workers())`，其中 `_output_workers()` 读 `batch.output_workers` 并归一到 `>=1`。投递生成时：

```python
_status(file=..., stage="文档生成", step="排队", pending=output_pool.pending)
print(f"[EVENT] {json.dumps({'event':'output_queue','phase':'submit','file':...,'pending':...})}")
```

`gui._handle_event` 增加 `output_queue` 分支，日志显示“排队 N 本”。只展示，不改状态。

## 5. P2 — 结构层冷却

### 5.1 状态与键

模块级：

```python
_LAYER_COOLDOWN_ERRORS = {"quota_error", "auth_error", "missing_api_key"}
_LAYER_COOLDOWNS: dict[tuple[str, str, bool], tuple[float, str]] = {}
```

键：`(base_url.rstrip("/"), model, bool(api_key))`。加入 `has_key` 是为了用户补上 Key 后不会继续被旧冷却挡住；不把 Key 值放进任何状态。

### 5.2 行为

- `_chat_layer()` 每次进入先查冷却：未过期 → 记 usage、发 `llm_layer` `phase="skip"`、`reason="cooldown"`、`cooldown_remaining_sec`，返回原 `error_type`，零网络请求。
- 请求失败后，若 `error_type ∈ _LAYER_COOLDOWN_ERRORS`，写 `until = time.monotonic() + cooldown_sec`；已有更晚的 until 不缩短。
- 预算耗尽不写冷却；`network_error` / `timeout` / `json_parse_error` / `empty_response` 不写冷却。
- `cooldown_sec <= 0` 关闭该行为，保留 usage/事件口径。

## 6. 兼容与风险

- `GenerateOptions` 新参数带默认值；所有现有调用方无需改。
- `recover_structure` / `FakeCascade` 接口不变：deadline 在 cascade 构造时注入，避免破坏测试替身。
- `LLMCascade.chat_json()` 新增可选内部参数不改变现有位置参数语义。
- `RateLimiter` 本身不改，避免波及其他 OCR 适配器。
- 并发提高后，`output_target` 同名冲突由 OS 文件锁和归属索引处理（CONTEXT 坑点 87 已有锁重试）；本任务依赖现有保护，不改归属逻辑。
- 主风险是“预算截断导致质量下降”：默认 300s 且只在结构 LLM 阶段截断，出书仍走确定性质检门与降级路径；用户可通过配置放宽或关闭。

## 7. 回滚

每个 P 独立提交：

- P0 有问题：`generation.structure.budget_sec: 0`。
- P1 有问题：`batch.output_workers: 1`；共享限流可单独回退该 commit。
- P2 有问题：`generation.structure.layer_cooldown_sec: 0`。
- P3 只涉及事件展示与计数，回退该 commit 不影响生成结果。

## 8. 验证策略

- 定向：`tests/generation/test_providers.py`、`tests/generation/test_llm_structure.py`、`tests/test_engine_lanes.py`、`tests/test_output_readability.py`。
- 全量：`scripts/verify.ps1`。
- 关键断言优先用假 session / 假 cascade，零真实 API；不因测试消耗外部额度。
