# 实施计划：OCR 引擎链统一管理（重写版，M2，逐切片）

> 前置：PRD D1-D4 已定；工件已收敛，待用户评审通过后 `task.py start`。
> 组织：单父任务 + 5 个顺序切片；切片依赖写在各切片「依赖/交接」，不靠任务树位置隐含。
> 每个切片 = 一个逻辑单元 = 一个 commit；失败留 `[WIP-FAIL]` 痕迹，禁止静默半完成。

## 切片 0：基线与备份（无代码改动）

- [ ] 记录 `git status`（用户已有 `config.yaml`/`model_cards.json` 未提交改动，逐字节保留）与 `git diff --stat`。
- [ ] 基线：`powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify.ps1 -Quick`。
  - 已知既有失败：混合行尾检查命中 `tests/test_metadata.py`、`tests/test_ocr_router.py`（两文件 `git diff` 为空，非本任务引入）。开工前与用户确认：用单独 `chore(tests): normalize line endings` commit 修复，或验收时按既有基线说明；不混进链改造提交。
- [ ] 复核 `research/chain-audit.md`（含第二轮复核新增证据）与当前 `config.yaml` 一致。

## 切片 1：两层模型与唯一出口（后端，可独立验证）

- [ ] 新增 `core/ocr_chains.py`：`ChainConfig` / `ResolvedChains` / `ChainEntry` / `ChainPolicy` / `Diagnostic` / `InertEntry` / `load_chain_config()` / `resolve_chains()` / `save_chain_config()` / `KEY_MAP`。
- [ ] 读取：`ocr.engines.fallback_order`、`lane_order`、`max_lanes`、已有 `*.enabled`、`mineru.fallback`、链级策略（熔断/等待/最小页数/质量门）；短名别名与旧 `document_order` 兼容集中在此。
- [ ] 写入：`config.yaml` 行式改写 + 备份 + YAML 自检 + 写后校验；**不写** `model_cards.json`/`.env`/manifest。
- [ ] 解析：`dispatch` 过滤 `document_level=False`（覆盖 `xf-ocr` inert）、**保留完整有序候选不按 max_lanes 截断**；`early_document`/`local_page` 由 `document_level` 拆分；`post_document` 按 primary 动态得出；`inert` 带原因；四段链统一返回 `ChainEntry`。
- [ ] 新增 `tests/test_ocr_chains.py`：AC-1/AC-1b（四段链 + `xf-ocr` inert + `max_lanes=0` 不截断 dispatch）、旧配置兼容、非法值回落、保存失败文件字节不变、不写 `model_cards.json`。
- 验证：`python -m pytest tests/test_ocr_chains.py tests/test_somark_fallback.py tests/test_auto_dispatch.py tests/test_main_engine_selection.py -q`
- 依赖/交接：本切片是下游唯一 API 来源；`ChainConfig` / `ResolvedChains` / 三个函数签名未稳定前不启动切片 2/3/4。

## 切片 2：CLI/编排层消费同一解析结果（跨模块）

- [ ] `main.py::_create_ocr_router`（`main.py:3367-3752`）：建 `engine_map` 后调 `resolve_chains()`，用结果填 `fallback_engines` / `early_document_fallback` / `document_fallback` / 自动分发 `_auto_docs`；删除 `main.py:3630-3706` 的自拼链。
- [ ] 自动分发池与批次分配（`main.py:4242-4266`、`core/engine_lanes.py:740-754`）从 `ResolvedChains.dispatch` 取顺序；保留“探测 `max_lanes+1`、收满 `max_lanes` 家即停”的现有行为，不改成“前 N 家分书、后面备份”。
- [ ] `max_lanes`：把解析移到 `default_card` 算出之后（`main.py:4109-4110`）；`--auto-lanes` 显式优先，否则仅当主卡为 `auto`/`auto-ocr` 时读 `ChainConfig.max_lanes`，其他主卡保持 0；修复 GUI 写、裸 CLI 不读的漂移。
- [ ] 删除 `main.py:3067` 的旧默认 `["xiaomi-ocr","paddleocr","rapid-ocr"]`，统一到模块默认。
- 验证：`python -m pytest tests/test_engine_lanes.py tests/test_router_worker_state.py tests/test_document_ocr.py tests/test_ocr_router.py tests/test_main_engine_selection.py -q` + `python scripts/smoke_xiaomi_engine.py`（若本机 Xiaomi 服务可用）
- 依赖/交接：依赖切片 1；输出「CLI 已完全从 `resolve_chains()` 装配」这一事实，切片 4 的体检判据与之同源。

## 切片 3：GUI「引擎链管理」页（前台，垂直切片）

- [ ] 新增页：配置视图（两条原始顺序 + 已存在 `enabled` 键的开关 + `mineru.fallback` + 熔断三键 + 等待秒数 + `document_fallback_min_pages` + 质量门 + `max_lanes`）；生效视图（四段链 + `inert` 原因 + 预览标注）；保存前 diff/诊断。
- [ ] 文案修正：`max_lanes=0` 写「单本串行（仍按分发顺序选引擎）」，不写「已关闭」；自动分发池写「探测 N+1 个候选，补满 N 家即停」，不写「后面的只作故障备份」（旧文案 `gui.py:8171-8176`）。
- [ ] `gui.py:389-403` `_local_ocr_ids()` 改读 `resolve_chains().local_page`，删 `_LOCAL_OCR_FALLBACK` 硬编码，保存后清 `_local_ocr_cache`（`gui.py:386`）。
- [ ] `gui.py:226-290` `_save_auto_dispatch` 变薄封装调 `save_chain_config()`（保留签名）；保存后刷新 `_refresh_conc_pool`/模型页 label/处理页摘要。
- [ ] 布局：860px 窗口真实 Tk 截图，控件不溢出（参考 `CONTEXT.md:4`）。
- 验证：`python -m pytest tests/test_gui_auto_dispatch.py tests/test_gui_probe_dispatch.py tests/test_gui_card_keys.py tests/test_judge_tab.py -q` + 截图
- 依赖/交接：依赖切片 1；与切片 2 可并行开发，但**验收必须在切片 2 之后串联**（确认 GUI 保存顺序真被 CLI 消费）。

## 切片 4：体检与脚本同步（一致性）

- [ ] `scripts/health_report.py` 新增「链路自洽」组复用 `Diagnostic`/`InertEntry`；**修掉** `document_fallback_wait_seconds` 的 NOOP 误报（`:48-52`，依据 `main.py:1395-1410,2967,4135` 真实读取）；`tests/test_health_report.py` 覆盖。
- [ ] 硬编码引擎集合脚本改引用模块常量/函数：`submission_recovery_report.py:34`、`monitor_check.py:35/50/137`、`smoke_xiaomi_engine.py:32`、`latex_delim_backfill.py:40`、`smoke_settlement_panel.py:85-95`；固定冒烟卡保留并注明理由。
- 验证：`python -m pytest tests/test_health_report.py tests/test_submission_ledger.py tests/test_engine_ledger_coverage.py -q`
- 依赖/交接：依赖切片 1（诊断 API）与切片 2（CLI 已切换），否则体检与运行时分裂。

## 切片 5：文档回写与全量验收

- 依赖/交接：依赖切片 1-4 全部完成；只统一行号与文档口径，不新增功能。
- [ ] 更新 `CONTEXT.md`（`:17,24-35,36-43,58,60,69,83,153-216,218-231,281,283`）与 `docs/CONTEXT_PITFALLS.md`（坑点 16 v3→v4，及 71/89/90/92/94/99）；行号/函数名与代码一致。
- [ ] 更新 `research/chain-audit.md`：标注哪些「现状」已被改写，保留旧证据作对比。
- [ ] 全量：`powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify.ps1`。
- [ ] 端到端串联：GUI 改链顺序 → 保存 → 起一小批 CLI → 日志核对 `[自动分发] 云端文档级顺序` 与 `Fallback 前置文档替代` 实际顺序一致；截图与日志落 `output/logs/`。
- [ ] 提交前：`git diff model_cards.json | Select-String 'sk-[A-Za-z0-9_-]{10,}'`（Key 红线）。

## 高风险文件与回滚点

| 文件 | 风险 | 回滚 |
|---|---|---|
| `core/ocr_chains.py` | 解析语义错 → 整条链跑偏 | 切片 1 单测锁四段链与 inert；API 未稳不启下游 |
| `main.py` | router 装配顺序错 | 切片 2 后跑 `smoke_xiaomi_engine.py` + 既有 fallback 测试；git revert |
| `gui.py` | 布局溢出、保存路径写错 | 每切片前截图；`_save_auto_dispatch` 保留原签名 |
| `config.yaml` | 覆盖用户未提交改动 | 行式改写 + 备份 + YAML 自检；AC-9 锁定 |
| `model_cards.json` | 明文 Key 误提交 | 提交前 grep；本任务不写该文件 |

## 完成定义

所有 AC 打勾、`verify.ps1` 全绿、GUI 截图与端到端日志在 `output/logs/` 留档、`CONTEXT.md` 已同步、改动按逻辑单元 commit；push 另需用户显式批准。
