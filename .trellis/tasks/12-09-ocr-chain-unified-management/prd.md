# OCR 引擎链统一管理：配置单一事实源 + 运行时解析 + 前台可管理

## Goal

把 OCR 的四条引擎链与链级策略做成**一处配置、一处解析、多处消费**的整体：`config.yaml` 是持久化唯一源，`core/ocr_chains.py` 是读取/校验/解析/写入唯一出口，GUI 能看见「配了什么」和「实际生效什么」，CLI 与体检脚本消费同一份解析结果。

## Decisions

- **D1（2026-12-09 用户裁决）**：管理前台取 **A 档——链拓扑 + 链级策略全管**。四段链顺序、各引擎 `enabled`、`mineru.fallback`、熔断、文档兜底等待、`document_fallback_min_pages`、质量门、`max_lanes` 全部进前台，一处保存全量生效。
- **D2（2026-12-09 设计复核）**：拆成 `ChainConfig`（持久化静态配置）与 `ResolvedChains`（按主引擎/引擎实例运行时解析）。**不要**把「后置文档兜底链」这类运行时派生结果写进配置文件；GUI 同时展示两个视图。
- **D3（2026-12-09 设计复核）**：取消 `BATCH_OCR_CHAIN_SPEC=0` 双路径回退开关——它会让 GUI 与 CLI 读不同源，违背本任务目标；回退只用 git revert + 写盘前备份。
- **D4（2026-12-09 设计复核）**：链管理只写 `config.yaml`；不写 `model_cards.json`、不写 `.env`、不碰按书 manifest（`output/logs/.engine_map_<slug>.json`）。这些是不同生命周期的数据。

## Background（已确认事实，完整证据见 research/chain-audit.md）

- SoMark 在 `fallback_order` 第 1 位、Xiaomi 第 2 位（`config.yaml:98-101`、`main.py:3664-3701`、`main.py:2011-2056`）；`lane_order` 是自动分发链，Xiaomi 按设计不进（`main.py:3648`）。
- 一条 `fallback_order` 列表在运行时被能力判定拆成「前置文档替代」与「本地逐页」，拆分依据是引擎实例的 `document_level`（`main.py:3694-3706`、`core/somark_cloud.py:277`、`core/xf_ocr_adapter.py:97`），不是配置里能静态看出的字段。
- 当前 `lane_order`（`config.yaml:117`）含 `xf-ocr`，但它是逐页引擎（`core/xf_ocr_adapter.py:97`），被 `main.py:3648` 静默过滤——这是「配了但没生效」的真实实例，GUI 必须能显示。
- `enabled` 键只存在于部分引擎（`config.yaml:8/10/13/51/65/74/84/95`），`xf-ocr` 和 `custom_1796122902`（云知声）没有该键；不能凭空造开关。
- `max_lanes` 由 GUI 写 `config.yaml:120` 并靠 `--auto-lanes` 传给 CLI（`gui.py:5206-5209`），裸 CLI 只读命令行值（`main.py:4092-4097`）。
- `document_fallback_wait_seconds` 被 `main.py:1395-1410,2967,4135` 真实读取，却被 `scripts/health_report.py:48-52` 列为「已知无作用配置」，体检与运行时口径冲突。
- `fallback_order` 三份定义、`lane_order` 四份定义；`docs/CONTEXT_PITFALLS.md:24` 仍是 v3 链。

## Requirements

- **FR-1 配置单一出口**：新增 `core/ocr_chains.py`，提供 `load_chain_config()` / `resolve_chains()` / `save_chain_config()` / `Diagnostic` / `InertEntry`。所有消费方从它取数，禁止各自直接读 `config.yaml` 拼链。
- **FR-2 两层模型**：`ChainConfig` 只表达持久化内容（原始 `fallback_order`、`dispatch_order`、`max_lanes`、`enabled`、`mineru.fallback`、链级策略）；`ResolvedChains` 表达按主引擎与引擎实例解析后的四段链 + `inert`（配了但被跳过）列表。`dispatch` 是**完整有序候选**（不按 `max_lanes` 截断，供 `AutoDispatchEngine` 按序换家）；真正开几条 lane 的池由 `auto_pool_cards(dispatch, max_lanes)` 单独截断。
- **FR-3 管理前台（A 档）**：GUI 增加「引擎链管理」页，同时显示「配置视图」（原始两条顺序、有 `enabled` 键的引擎开关、`mineru.fallback`、熔断三键、等待秒数、最小页数、质量门、`max_lanes`）与「生效视图」（四段链 + inert 原因）；保存前预览差异与诊断，一次保存全量生效。
- **FR-4 前后一致**：GUI 的生效视图与 CLI 的 `resolve_chains()` 用同一函数（GUI 无 `engine_map` 时传卡片级能力提示进入预览模式，并明确标注「实际批次以 CLI 解析为准」）；裸 CLI 只在**主卡为 auto-ocr** 时读 `config.yaml` 的 `max_lanes`，命令行 `--auto-lanes` 显式覆盖，非 auto 主卡仍为 0；GUI 保存后下一批次 CLI 得到相同链。
- **FR-4b 运行语义如实呈现**：`max_lanes=0` 的真实语义是「自动分发单本串行」，不是「关闭自动分发」（`gui.py:8176` 旧文案错误，需改）；自动分发池是「探测 `max_lanes+1` 个候选、补满 `max_lanes` 家即停」，不是「前 N 家分书、后面只作备份」（`main.py:4251,4265` 旧文案错误，需改）。
- **FR-5 全模块同步**：`main.py::_create_ocr_router`、自动分发池/批次分配、`core/engine_lanes.py`、`scripts/health_report.py`、硬编码引擎 id 的脚本、单测、`CONTEXT.md`/坑点文档在同任务内同步。
- **FR-6 兼容**：`document_order`、卡 `extra.document_order`、短名别名继续可读；旧配置缺字段按默认值工作；`xf-ocr` 这类「配置无效」项不删除用户配置，只标记 inert。
- **FR-7 安全写入**：只改 `config.yaml` 中已知键的行，保留注释与用户未提交改动；写前备份到 `output/logs/config.backup_<stamp>.yaml`，写前 YAML 全量自检 + 写后校验目标值，失败不留半截文件。
- **FR-8 不越界**：不改适配器实现、不新增/退役引擎、不调单引擎超时/重试、不写 `model_cards.json`/`.env`/按书 manifest、不动判分/复核链路。

## Acceptance Criteria

- [ ] **AC-1** `from core.ocr_chains import load_chain_config, resolve_chains` 能构造两层对象：`ChainConfig.fallback_order == ["somark-ocr","xiaomi-ocr","rapid-ocr"]`、`ChainConfig.dispatch_order` 等于当前 `config.yaml:117`；用当前 `engine_map` 解析后 `early_document` 为 SoMark、`local_page` 为 Xiaomi/Rapid、`dispatch` 是完整有序候选且不含 `xf-ocr`，其 `inert` 含明确原因。
- [ ] **AC-1b** `max_lanes=0` 时 `resolve_chains().dispatch` 仍是完整候选（不截断）；`auto_pool_cards(dispatch, 0)` 至少保留 1 家（`tests/test_engine_lanes.py:277-281` 现有断言不破）；GUI 文案不再写“已关闭”。
- [ ] **AC-2** `main.py::_create_ocr_router` 与自动分发池/批次分配不再自行拼 `lane_order`/`fallback_order`，改为调用 `resolve_chains()`；`tests/test_somark_fallback.py`、`tests/test_auto_dispatch.py`、`tests/test_main_engine_selection.py` 全绿。
- [ ] **AC-3** GUI「引擎链管理」页的配置视图与生效视图来自同一模块；改动顺序/开关/策略并保存后重新 `load_chain_config()` 得到相同值；保存失败时 `config.yaml` 逐字节不变；`xf-ocr` 在生效视图标为 inert 且给出原因。
- [ ] **AC-4** `gui.py:389-403` `_local_ocr_ids()` 改从 `resolve_chains().local_page` 取，不再硬编码 `_LOCAL_OCR_FALLBACK`、不再读错路径；保存后缓存失效。
- [ ] **AC-5** `scripts/health_report.py` 新增「链路自洽」组（复用 `Diagnostic` + `InertEntry`），并消除 `document_fallback_wait_seconds` 的 NOOP 误报；`tests/test_health_report.py` 覆盖。
- [ ] **AC-6** 裸 CLI（不经 GUI）读 `config.yaml` 的 `max_lanes`，`--auto-lanes` 仍可覆盖；`scripts/submission_recovery_report.py`、`scripts/monitor_check.py` 等硬编码集合改为引用模块常量/函数，固定冒烟卡保留并注释。
- [ ] **AC-7** `CONTEXT.md` 的引擎档位/兜底链 v4/配置/关键文件与 `docs/CONTEXT_PITFALLS.md` 坑点 16 更新为 v4 且与生效配置一致；行号/函数名与代码一致。
- [ ] **AC-8** `powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify.ps1` 全绿（先处理既有基线：`tests/test_metadata.py`、`tests/test_ocr_router.py` 混合行尾导致 `-Quick` 失败，两文件当前 `git diff` 为空，需单独 chore commit 规范化或经用户同意后处理）；GUI 真实 Tk 截图证明 860px 窗口不溢出；端到端串联日志证明 GUI 保存的顺序被 CLI 消费。
- [ ] **AC-9** 用户未提交的 `config.yaml`/`model_cards.json` 改动在本次工作中逐字节保留。

## Constraints

- SQLite WAL + `threading.Lock()`，写走 `Database._exec`（本任务不新增表）。
- 错误带 `error_type` 走 router 兜底，禁止裸抛；禁止 `except: return []`。
- `model_cards.json` 的 `api_key` 保持空串 + `api_key_env`；提交前 `git diff model_cards.json | Select-String 'sk-[A-Za-z0-9_-]{10,}'`。
- M2 工作流：`Open→Design(含切片)→Build(逐切片)→Verify(串联)→Archive`；一个逻辑单元一个 commit；push 需显式批准。
- 多交付物组织：单父任务 + 5 个顺序切片，不拆子任务；切片依赖写在 `implement.md`，不靠任务树位置隐含。

## Out of Scope（明确列出，避免被当成遗漏）

- 引擎内部 tune：`mineru.daily_file_cap` / `max_inflight` / `transient_cooldown_seconds` / `timeout_cooldown_cap_seconds` / `probe_task_timeout_seconds` / `pending_abort_seconds`、各卡 `request_timeout`/`chunk_pages`/`rpm` 等——属于单引擎策略，不是链拓扑。
- 按书 manifest（`--file-engines`）、`slots.ocr` 全局默认卡选择、卡片 Key 填写——生命周期与链配置不同。
- 判分卡（Jev）/整页复核卡链路；预处理器 `preprocess.denoise`。
- 新增/退役引擎与适配器改造。

## Open Questions

无（D1-D4 已定；工件已收敛，待用户评审后 `task.py start`）。
