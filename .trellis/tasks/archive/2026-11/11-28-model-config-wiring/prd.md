# 模型配置前端到后端生效性排查与修复

## Goal

用户反馈「前端模型管理面板填了没用、实际还是走老路子」「工作槽位里填了名字，下拉仍显示 CUSTOM」。本任务核实这些现象的真实根因，并修复其中属于缺陷的部分，让前端配置与实际运行的对应关系可见、可信。

## Background（已核实事实，2026-11-28）

### 1. 工作槽位显示 CUSTOM 的根因：下拉绑定的是卡片 id，不是显示名

- `gui.py:6963-6964` `_all_visual_ids()` 返回 `[c["id"] for c in visual_cards]`；`gui.py:7105-7107` 下拉 `values=ids`，`StringVar` 也存 id。
- 自定义卡创建时 `gui.py:8352` `card_id = f"custom_{int(time.time())}"`；编辑框的「显示名称」（`gui.py:8122`）只改 `name`，id 不变。
- 实测 `model_cards.json`：`slots.ocr = "custom_1795848732"`，该卡 `name = "u2-ocr"` → 下拉显示 `custom_*`，用户以为命名没生效。
- **不是硬编码**：`slots` 存 id 是正确契约（后端 `_resolve_ocr_card` 按 id 找卡；`gui.py:4602` 子进程收 `--ocr-card <id>`）。缺陷在下拉的**显示文本**没有反映 `name`。

### 2. 结构层 LLM 后端链路确实存在，不是「完全不调用」

- `core/generation/pipeline.py:227` `LLMCascade(load_struct_layers())`；`providers.py:351-395` 从 `model_cards.json` 的 `struct_cards.layers` 读取；`providers.py:293-348` 真实 POST `/chat/completions`。
- 当前 `model_cards.json` 有 6 个结构层（含 modelbest / 阶跃 / ModelVerse / AMD / MiniMax / DeepSeek）。
- `output/structure_cache` 有 560 个 outline 缓存文件。

### 3. 「填了不调用」的真实机制：缓存 key 不含模型配置

- `core/generation/polish.py:50-62` `compute_cache_key(file_path, page_blocks)` 只由文件路径 + 每页内容 hash 组成，**不含结构层模型/端点**。
- `pipeline.py:208-225`：命中缓存直接复用旧 outline，`llm_calls` 记空、`cache_hit=True`，本轮零 LLM 调用。
- 后果：换模型/换端点后重输出同一本书，仍走旧缓存 → 用户观察到的正是「换了个模型，跑出来还是老样子」。

### 4. 「看不到调用」的机制：结构层调用不落 usage_calls

- 实测 `output/batch_ocr.db` 的 `usage_calls` 共 88338 行，`stage` 全为 `recognize`，**没有一条 structure**。
- 结构层 usage 只在 pipeline 的 `report["llm_calls"]` 里（`pipeline.py:292`），而 report 默认不落盘（`CONTEXT.md` 质量信息走 GUI `[EVENT]` / 日志）。
- 后果：用户从账本/日志无法确认结构层是否真的调用过，加深「虚填假填」的判断。

### 5. GUI 保存路径是正常的

- `gui.py:6900-6907` `_save_cards` 写 `model_cards.json` 并同步 `.env`；`gui.py:7603-7606` 结构层编辑也写同一文件。
- `providers.py:29,358` 后端从 `PROJECT_ROOT/model_cards.json` 读取；GUI 子进程（`gui.py:4596-4607`）不传结构层参数，靠该文件共享 → 链路通。
- 结构层「测试」按钮（`gui.py:7504-7519`）的 Key 解析口径与后端一致。
- **注意**：当前 `model_cards.json` 有 6 处明文 `api_key`（用户本地未提交改动），本任务不提交该文件、不回显 Key。

## Requirements

- **R1（显示）**：工作槽位下拉显示卡片的「显示名称」；槽位持久化值仍是卡片 id，不改变 `slots` / `--ocr-card` / manifest 的既有数据契约。
- **R2（生效）**：结构层配置变更（模型、端点、层顺序）后，用户对同一本书重输出时，应能真实按新配置调用 LLM，而不是被旧 outline 缓存挡住。**决策（2026-11-28 用户拍板）：采用自动失效**——把配置指纹纳入 outline 缓存 key；接受旧缓存 560 份全部失效、下批重输出每本书多约 1 次 LLM 调用的一次性成本。
- **R3（可观测）**：用户能在一处看到结构层「本次是否调用、是否命中缓存、实际用的模型/层」，不必读源码。
- **R4（不回归）**：未改配置时的纯重输出仍命中缓存、零 LLM 调用；OCR 卡片选择的端到端链路不受影响。
- **R5（安全）**：不把新明文 Key 写进被 git 跟踪的 `model_cards.json`；不提交用户本地含明文 Key 的配置改动。

## Acceptance Criteria

- [ ] AC1：创建/编辑自定义卡并显示命名后，工作槽位下拉立即显示该命名；`slots.ocr` 仍是原 id；重启 GUI 后显示保持。
- [ ] AC2：改结构层模型后重输出同一本书，能观察到本次 LLM 调用（缓存不再命中），且调用使用新模型/端点。
- [ ] AC3：不改任何配置、同一本书纯重输出，仍 `cache_hit=True` 且 `llm_calls=[]`。
- [ ] AC4：结构层本次调用信息在 GUI 或日志可见（含命中缓存/降级/实际模型）。
- [ ] AC5：定向测试 + 全量 pytest 通过；`git status` 中 `model_cards.json`/`config.yaml` 的本地改动未被 stage。

## Out of Scope

- 不重构整体 GUI 架构、不引入新模型管理页面。
- 不改变 OCR 引擎分派、兜底链、并发与额度策略。
- 不处理用户本地 `model_cards.json` 里的明文 Key（属用户配置，提交前另行清理/轮换）。
- 不做真实付费 LLM 调用验收（需用户授权）。

## 已定决策

- 缓存策略：自动失效（指纹纳入 key），详见 R2。无遗留阻塞问题。
