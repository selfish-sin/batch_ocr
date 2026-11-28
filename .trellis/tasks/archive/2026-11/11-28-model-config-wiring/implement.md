# Implement — 模型配置前端到后端生效性

## 顺序（按依赖，逐切片提交）

### 切片 1：缓存 key 纳入结构层配置指纹（后端，先做，可独立验收）

1. `core/generation/providers.py`：新增 `struct_signature(layers)` 纯函数（无 api_key/name，含 base_url/model/temperature/reasoning_effort/max_tokens + 层顺序）。
2. `core/generation/polish.py:50` `compute_cache_key` 加可选 `structure_signature=""` 参数并混入 hash。
3. `core/generation/pipeline.py:175,227`：④ 之前 `layers = load_struct_layers()`；`cache_key = compute_cache_key(..., struct_signature(layers))`；`LLMCascade(layers)` 复用。
4. 新增 `tests/generation/test_structure_signature.py`：改 model/base_url/temperature/reasoning_effort/max_tokens/顺序 → key 变；改 api_key/name → key 不变；同配置 → key 稳定。
5. 验证：`python -m pytest tests/generation/test_cache.py tests/generation/test_structure_signature.py tests/generation/test_providers.py -q`
6. 提交：`fix(generation): 结构层配置变更自动失效 outline 缓存`

### 切片 2：工作槽位下拉显示显示名（GUI）

1. `gui.py` 新增模块级纯函数 `card_display_options(cards, pool_type) -> list[(label, id)]`（同 `_task_card_options` 口径）。
2. `gui.py:7091-7111` 下拉构造：values 用 labels，建 `{label: id}`，选中事件映射回 id 写 `slot_vars`（仍触发 `_save_cards`）；初始 var 由当前 id 反查 label（查不到用 id）。
3. `gui.py:7755-7766` `_render_card_pools` 同步刷新 values 与映射；fallback 逻辑保持写 id。
4. 新增 `tests/test_gui_slot_labels.py`：纯函数覆盖 name/id 回退、重名后缀、id 保真；若能无头构造 GUI，冒烟断言「选中显示名后 slot_vars 仍是 id、落盘 slots.ocr 是 id」。
5. 验证：`python -m pytest tests/test_gui_slot_labels.py tests/test_gui_tier.py -q`
6. 提交：`fix(gui): 工作槽位下拉显示模型名称而非卡片 id`

### 切片 3：结构层调用可见（pipeline + GUI）

1. `core/generation/pipeline.py` 的 `llm` stage 事件与 `report` 增加脱敏字段：`structure_source`（cache/llm/none）、`active_models`（层显示名+模型）。
2. `gui.py:4823-4830` 结构分析分支：把 `active_models`/`structure_source` 显示到 `engine_var`，并纳入 `_v2_stats` 结算摘要（复用现有 `(calls, cache_hits)` 结构，加 models 字段）。
3. 新增测试：pipeline progress 事件字段 + GUI 消费（纯函数或无头冒烟）。
4. 验证：定向 pytest + 真实 GUI 冒烟（构造界面 + 注入 `[STATUS]` 行，看 engine_var 文本）。
5. 提交：`feat(gui): 显示结构恢复实际生效层与缓存命中`

### 切片 4：收尾验收（不提交代码）

1. 全量 `python -m pytest tests -q`（基线 991 passed，本任务新增用例应全绿）。
2. `powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify.ps1 -Quick`
3. 安全复检：`git diff --stat` + `git diff model_cards.json | Select-String 'sk-[A-Za-z0-9_-]{10,}'`（本地改动不得 stage、不得回显）。
4. codegraph 复核无重复实现（尤其 `struct_signature` / `card_display_options`）。
5. 如实记录未验证项：真实付费 LLM 端到端调用、用户人工 GUI 点选走查。

## 验证命令速查

```bash
python -m pytest tests/generation/test_structure_signature.py tests/generation/test_cache.py -q
python -m pytest tests/test_gui_slot_labels.py tests/test_gui_tier.py -q
python -m pytest tests -q
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify.ps1 -Quick
```

## 回滚点

- 切片 1：`compute_cache_key` 第三参默认空 + 不传即旧行为；回滚只删 pipeline 传参。
- 切片 2：`values=ids` + 删除 label 映射即可回到原显示。
- 切片 3：删事件字段与 GUI 分支即可。

## 完成前检查（2026-11-28 收尾）

- [x] PRD/design/implement 三件齐全，`task.py validate` 通过
- [x] 4 个逻辑单元独立 commit：`c608067`/`c815475`/`acdd852`/`4bad95d`（+ 回写 `fc9d24b`），均不含 config.yaml / model_cards.json
- [x] 全量 pytest **1010 passed**、verify.ps1 -Quick **VERIFY OK**
- [x] codegraph 复核 `struct_signature`/`card_display_options` 无重复实现
- [x] CONTEXT.md 与 spec §8 已回写

## 验收结论

- AC1 ✅ 纯函数 + Tk 冒烟验证「选中显示名 → slot_vars 存 id」；改名后 `_render_card_pools` 刷新（未做用户人工 GUI 点选走查）
- AC2 ✅ 签名纳入缓存 key + 定向单测逐字段验证；**未做真实付费 LLM 端到端调用**（需用户授权）
- AC3 ✅ `test_render_report` 同配置两次运行命中缓存，全量绿
- AC4 ✅ `structure_source`/`active_models` 进 `[STATUS]` 与 GUI 显示，4 例定向测试通过
- AC5 ✅ 1010 passed；`git status` 中 config.yaml / model_cards.json 仍未 stage
