# Design — 模型配置前端到后端生效性

## 边界与数据流

```
GUI 卡片编辑 ──写──> model_cards.json ──读──> 子进程 main.run_output
   │                      │                        │
   │  slots.ocr=id        │ struct_cards.layers    ├─ --ocr-card <id> → _create_ocr_router（OCR，已通）
   │                      │                        └─ pipeline.generate → load_struct_layers → LLMCascade（结构层，已通）
   └─ 下拉显示（本次改）   └─ 缓存指纹（本次改）          └─ cache key 含模型指纹 → 换模型自动失效（本次改）
```

## 改动 1：工作槽位下拉显示显示名，存储仍为 id

- 保留 `slot_vars` 语义不变（存 id，20+ 处依赖：`gui.py:2780,3115,4358,4579,6794,7208,7781,...`），避免触碰 `slots` / `--ocr-card` / manifest 契约。
- 新增纯函数 `card_display_options(cards, pool_type)`（可放 `gui.py` 模块级，便于单测）：返回 `[(label, card_id)]`，label 取 `name or id`，与 `_task_card_options`（`gui.py:3766-3781`）同口径（重名追加 `[id]`）。
- `gui.py:7098-7111`：下拉 `values` 改为 label 列表，新增 `values→id` 的 dict；`<<ComboboxSelected>>` handler 里把选中 label 映射回 id 写入 `slot_vars`（仍触发 `_save_cards` 与联动）。初始 `StringVar` 由当前 id 反查 label。
- `gui.py:7755-7766` `_render_card_pools`：刷新 values 时用同一 helper；fallback 挑卡后同步把 `slot_vars` 设为 id（不改逻辑）。
- id 不在选项里时（卡片被删）保留原 id 值，不静默改选。
- 风险：Sized with duplicate labels — helper 用 `{label: id}` 时需重复 label 加后缀，避免映射歧义。

## 改动 2：outline 缓存 key 纳入结构层配置指纹

- `core/generation/polish.py:50` `compute_cache_key(file_path, page_blocks, structure_signature: str = "")`：新增**可选**第三参，追加进 hash；默认空串，旧调用（`tests/generation/test_cache.py:50-58`）行为不变。
- `core/generation/providers.py` 新增纯函数 `struct_signature(layers: list[LLMLayer]) -> str`：按层顺序取 `(base_url, model, temperature, reasoning_effort, max_tokens)`（**不含 api_key / name**，避免 Key 进缓存名、避免改显示名导致无谓失效），用 `hashlib.sha256(json.dumps(..., sort_keys=True))`。
- `core/generation/pipeline.py:175,227`：在 ④ 之前先 `layers = load_struct_layers()`，用 `struct_signature(layers)` 算 cache_key；`LLMCascade(layers)` 复用同一份，避免重复读文件。缓存路径命名不变（仍是 560 份旧 key 自然失效，不主动删文件——保留回滚能力）。
- 兼容性：新增字段是 hash 输入，不读旧缓存；`--force` 语义不变。可回滚 = 去掉签名参数即恢复旧 key。

## 改动 3：结构层调用可见

- 不写 `usage_calls`（schema/记账链属识别侧，改它超出范围）；改用现有 `[STATUS]` 协议：
  - `pipeline.py` 在 ④ 的 `llm` stage 事件增加 `structure_source`（`cache` / `llm` / `none`）与 `active_models`（生效层的 `name(model)` 列表，脱敏）。
  - `main.py:239-254` `_v2_progress_cb` 已把 progress dict 的额外字段透传为 `[STATUS]` 行（无需改 main）。
  - `gui.py:4823-4830` 在 `stage == 文档生成 / step == 结构分析` 分支：把 `active_models` 显示在 `engine_var`（或追加 `_v2_stats` 摘要），使「本次用了哪层/命中缓存」在主界面可见。
- 日志也可见：`[STATUS]` 行本身进入批次日志（现有机制），不另加日志代码。

## 取舍

- **不**把显示名写进 `slots`：`slots`/manifest/`--ocr-card` 全链路按 id 工作，改存储会牵动后端契约；只改显示层。
- **不**主动删除 560 份旧缓存：签名变化使旧 key 不命中；删文件不可逆且违背项目「可恢复」纪律。
- **不**把 api_key 纳入签名或 UI 回显：防 Key 泄露到缓存文件名/日志（项目红线）。
- 修改 `struct_cards` 的 `name` 字段不会让缓存失效（名字不参与 LLM 调用）。

## 风险与回滚

| 风险 | 缓解 / 回滚 |
|---|---|
| 下拉 label 映射错选中卡片 | 纯函数单测 + 真实 Tk 冒烟（选中后断言 slot id）；出问题恢复 `values=ids` 两行 |
| 缓存签名漏字段导致改配置仍不失效 | 单测逐字段（model/base_url/temperature/reasoning_effort/max_tokens）断言 key 变化 |
| 一次性多花 LLM 调用 | 用户已确认接受；GUI 统计会显示本次调用次数 |
| 本地 config/model_cards 明文 Key | 全程不 stage、不回显；提交前 `git diff --stat` 确认只含代码/测试/任务工件 |
