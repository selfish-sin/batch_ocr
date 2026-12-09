# OCR 引擎链现状审计（2026-12-09，只读）

> 本文件是本任务的调研证据底稿。所有结论均带 `path:line`，供 prd/design/implement 引用。
> 工作树状态：本轮开始时 `config.yaml` / `model_cards.json` 有用户未提交改动，未改动、未覆盖。

## 1. 用户问题的直接回答

**问：SoMark（搜 mark）当前什么位置？为什么看起来没放在小米视觉之前？**

- 答：SoMark 在「前置文档替代链」里**确实排第一**，就在 Xiaomi-OCR-0 之前；用户看的列表是「自动分发链」，那条链里 Xiaomi 按设计根本不参与。
- 前置救援链证据：`config.yaml:98-101` 注释明写「SoMark 作为 Xiaomi 的云端替代，排在 Xiaomi 之前」，值 `fallback_order: ["somark-ocr", "xiaomi-ocr", "rapid-ocr"]`；`main.py:3664-3701` 把文档级引擎（SoMark）分流进 `early_doc_engines`、逐页引擎（Xiaomi/Rapid）进 `fallback_engines`；`main.py:2011-2056` 执行顺序为「主引擎 → SoMark 前置救援 → MinerU 后置救援 → 本地逐页链」；`CONTEXT.md:36-41` 同口径。
- 自动分发链证据：`config.yaml:106-120` 的 `lane_order` 当前值 `["mineru-ocr", "custom_1796122902", "xf-ocr", "paddleocr-vl-1.6"]`，**无 SoMark**；默认池本含 SoMark（`core/engine_lanes.py:505-510`），但显式 `lane_order` 覆盖默认发现（`core/engine_lanes.py:740-754`）。Xiaomi 被排除的原因是本地逐页引擎不具备 `document_level`（`main.py:3648`），且卡片 `is_local/local_server` 被自动池过滤（`model_cards.json:27,30`；`core/engine_lanes.py:792-794`）。
- 用户未提交的 `lane_order` 改动只把云知声卡 `custom_1796122902`（`model_cards.json:122-127`）从第 4 位提到第 2 位；`fallback_order` 未动，SoMark 在 Xiaomi 之前的关系未被改变。

## 2. 四条链的事实表

| 链 | 顺序来源 | 当前顺序 | SoMark | Xiaomi | 执行点 |
|---|---|---|---|---|---|
| A 主引擎/自动分发 `lane_order` | `config.yaml:117` → `main.py:3630` → `core/engine_lanes.py:740-754` | MinerU → 云知声 → 讯飞 → PaddleOCR-VL | 不在（被显式配置挤出默认池） | 不在（非 document_level） | `core/auto_dispatch.py:184-205`，0 产出才换家 |
| B 前置文档替代（early document fallback） | `config.yaml:101` → `main.py:3665` → `main.py:3694-3701` | SoMark 第 1 | **第 1** | 第 2（在逐页链） | `main.py:2027-2036` |
| C 本地逐页链 | `fallback_order` 过滤文档级项（`main.py:3683-3706`） | Xiaomi → Rapid | 不在（文档级禁入逐页） | 第 1 | router `_fallbacks`；`core/ocr_router.py:265-273` |
| D 后置文档兜底 | `config.yaml:37` `mineru.fallback` → `main.py:3716-3724` | 只有 MinerU（主引擎非文档级时） | 不在 | 不在 | `main.py:2039-2047` |

补充：选 auto-ocr 时 D 恒为空（主引擎已是文档级，避免整本双倍计费，`CONTEXT.md:43`）；端到端终点为 error（`CONTEXT.md:41`）。

## 3. 配置项事实源与读写方（现状）

| 键 | 值 | 后端读 | GUI 写 | GUI 读 | 状态 |
|---|---|---|---|---|---|
| `ocr.engines.fallback_order` (`config.yaml:101`) | somark→xiaomi→rapid | `main.py:3665` | 无 | `gui.py:398`（**路径写错**） | 无前台入口 |
| `ocr.engines.auto_dispatch.lane_order` (`config.yaml:117`) | 4 家，无 SoMark | `main.py:3630`、`main.py:4249` | `gui.py:226-290` | `gui.py:293-310`、`gui.py:525-535` | 前后端一致 |
| `ocr.engines.auto_dispatch.max_lanes` (`config.yaml:120`) | 4 | CLI 不直接读，经 `--auto-lanes`（`gui.py:5206-5209`） | `gui.py:272-275` | `gui.py:305-309` | CLI 裸跑不生效 |
| `ocr.engines.mineru.fallback` (`config.yaml:37`) | true | `main.py:3402` → `3716-3724` | 无 | 无 | 无前台入口 |
| `ocr.engines.*.enabled` (`config.yaml:8/10/64/94/95`) | 多项 | `main.py:3393-3404,3476` | 无 | 无 | 无前台入口 |
| `ocr.circuit_breaker.*` (`config.yaml:128-137`) | 5 次/30s/300s | `main.py:4134,3739-3748` | 无 | 无 | 无前台入口 |
| `ocr.document_fallback_wait_seconds` (`config.yaml:143`) | 120 | `main.py:4135,3750` | 无 | 无 | 无前台入口 |
| `ocr.document_fallback_min_pages` (`config.yaml:147`) | — | `main.py:4088` | 无 | 无 | 无前台入口 |
| `ocr.quality_gate.enabled` (`config.yaml:154`) | true | `main.py:4136,2970` | 无 | 无 | 无前台入口 |
| `slots.ocr` (`model_cards.json:2-4`) | auto-ocr | `main.py:3599-3618` | `gui.py:7759-7761` | `gui.py:8013-8029` | 前后端一致 |

## 4. GUI 现状与前台管理缺口

- 已有「编辑分发池」弹窗：`gui.py:8182-8336`（三态勾选 `8210-8257`、排序 `8263-8294`、并发 `8298-8305`、保存 `8307-8334`），处理页也有入口 `gui.py:2417-2433`。保存只改 `lane_order`/`max_lanes`（`gui.py:226-290`，行式改写+写盘前 YAML 自检）。
- `fallback_order` **没有前台入口**：全仓 GUI 侧只有 `gui.py:382-403` 的 `_LOCAL_OCR_FALLBACK` 硬编码与只读函数；`gui.py:398` 读 `cfg["ocr"]["fallback_order"]`，真实键在 `cfg["ocr"]["engines"]["fallback_order"]`，因此永远回落到 `gui.py:385` 的硬编码 `("xiaomi-ocr", "rapid-ocr")`，且 `_local_ocr_cache`（`gui.py:386`）一次进程只算一次。
- 保存通道三条且无统一出口：config.yaml 行式改写（`gui.py:182-223,226-290`）、model_cards.json 原子写（`gui.py:9431-9438`）但精度设置绕过原子写（`gui.py:8530-8531`）、.env 写（`gui.py:7770-7812,7951-7978`）。一致性靠共享路径常量、注释约定与保存后手工刷新（`gui.py:7714-7738,8326-8329`）。
- 生效时机：GUI 每批 `subprocess.Popen` 新 CLI 进程（`gui.py:3985-3988,4948-4951`），配置写入后下一批生效；运行中批次不热加载。

## 5. 一致性隐患（逐条带证据）

1. `fallback_order` 三份来源：`config.yaml:101`（生效）、`main.py:3334`（代码默认）、`main.py:3067`（旧默认 `["xiaomi-ocr","paddleocr","rapid-ocr"]`，含已退役 `paddleocr`）。
2. 自动分发顺序四份：`config.yaml:117` `lane_order`（生效）、`config.yaml:108` `document_order`（兼容）、`model_cards.json:15-17` 卡 `extra.document_order`、`core/engine_lanes.py:505-510` `AUTO_POOL_ORDER` 默认。优先级 `main.py:3630-3633`。
3. `gui.py:398` 路径错；`gui.py:346` 又兼容旧 `ocr.auto_dispatch`，与 `gui.py:296-297` 的「不兼容旧路径」自相矛盾。
4. 卡片可用性两个口径：`config.yaml` `*.enabled` 与 `model_cards.json` 卡片存在 + `.env` Key（`gui.py:7980-7995`）；卡片有 Key 但 config 禁用 → `main.py:3602` 报 `primary_card_problem`。视觉卡无 `enabled` 字段。
5. 文档漂移：`CONTEXT.md:28,60` 写默认 4 家含 SoMark，`config.yaml:117` 实际无 SoMark；`docs/CONTEXT_PITFALLS.md:24` 坑点 16 仍是 v3 链（含 paddle/云端 paddle-cloud）。
6. 脚本硬编码：`scripts/submission_recovery_report.py:34`、`scripts/monitor_check.py:35,50,137`、`scripts/smoke_xiaomi_engine.py:32`、`scripts/latex_delim_backfill.py:40`、`scripts/smoke_settlement_panel.py:85-95`。
7. `health_report.py` 的「卡片协议自洽」（`scripts/health_report.py:716-820`）查协议/适配器/Key/判分模式，但**不校验链顺序本身**；`fallback_order` 只扫退役残留（`:302-309`）。

## 6. 测试/文档影响清单

- 必改测试：`tests/test_somark_fallback.py:59-64,148-174`、`tests/test_auto_dispatch.py:270-330`、`tests/test_gui_auto_dispatch.py:26-107`、`tests/test_engine_lanes.py:277-281,322-344`、`tests/test_main_engine_selection.py:235-292`（`paddleocr` 字面量）、`tests/test_health_report.py:68-137,234-327`。
- 连带测试：`tests/test_ocr_router.py`、`tests/test_document_ocr.py`、`tests/test_xiaomi_engine.py`、`tests/test_extra_engines.py`、`tests/test_engine_ledger_coverage.py`、`tests/test_router_worker_state.py`、`tests/test_card_protocol.py`。
- 文档：`CONTEXT.md:17,24-35,36-43,58,60,69,83,153-216,218-231,281,283`；`docs/CONTEXT_PITFALLS.md:24`（坑点 16 v3→v4）、`:121`（71）、`:153-158`（89/90/92/94）、`:163`（99）。
- 验证：M2 要求 `verify` + 端到端串联验收（`AGENT_WORKFLOW.md:135,284-305`），项目命令 `powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify.ps1`（`CONTEXT.md:247-249`）。

## 7. 约束与风险

- 禁止静默吞错（`AGENT_WORKFLOW.md:180`）；配置写盘必须先校验后写、失败不留半截（`gui.py:227-231` 现有做法）。
- 不碰 `.env` 明文 Key；`model_cards.json` 里 `api_key` 必须空串、`api_key_env` 指向键名（全局记忆 2026-11-26 红线）。
- 用户未提交改动不得覆盖：新方案的写入必须基于「读原文→行式改→写回」，不要整文件重写丢注释/丢改动。
- 新引擎/退役引擎不在本任务范围；只做「已有引擎的链与策略可管理」。

## 8. 第二轮设计复核新增证据（2026-12-09）

> 用户要求复核规划质量后补查。以下事实直接推翻了第一版设计的两处假设。

1. **后置文档兜底链是运行时派生，不是静态配置**：`main.py:3611-3618` 按所选卡定 primary，`main.py:3653-3656` auto 卡又覆盖 primary；`main.py:3721-3724` 只有在 primary 非文档级时才挂 MinerU。因此 `post_document_fallbacks` 不能存进 `ChainConfig`，必须由 `resolve_chains(cfg, primary, engine_map, cards)` 算出。
2. **能力判定只能来自引擎实例**：`core/engine_lanes.py:714-727` 的 `auto_is_document_level()` 显式接受 `engine` 并读 `engine.document_level`；适配器各自声明：`core/somark_cloud.py:277=True`、`core/paddleocr_vl_cloud.py:280=True`、`core/unisound_async_adapter.py:332=True`、`core/xf_ocr_adapter.py:97=False`、`core/openai_compat_ocr.py:134=False`、`core/modelbest_ocr.py:69=False`。GUI 不能只靠配置文本判定链归属。
3. **`xf-ocr` 是“配了但不生效”的现存实例**：`config.yaml:117` 把 `xf-ocr` 写进 `lane_order`，但 `core/xf_ocr_adapter.py:97` 是逐页引擎，`main.py:3648` 直接忽略。`CONTEXT.md:4` 也有「xf-ocr 是逐页引擎、启动时被静默丢弃」的记录。新设计必须在生效视图把它列为 inert。
4. **`enabled` 键只覆盖部分引擎**：`config.yaml:8/10/13/51/65/74/84/95`。`xf-ocr` 与 `custom_1796122902`（云知声，`model_cards.json:122-127`）**没有** `enabled` 键；GUI 不应凭空造开关。
5. **`document_fallback_wait_seconds` 口径冲突**：`main.py:1395-1410` 的 `_wait_for_primary_recovery()` 明确读它（`main.py:1403`），`main.py:2967` 创建 router 时传入，`main.py:4135` 装配时再读；但 `scripts/health_report.py:48-52` 把它列为 `_KNOWN_NOOP`，`tests/test_health_report.py:80,92` 锁了这个 WARN。把它纳入前台管理前必须先修掉体检误报。
6. **`max_lanes` 裸 CLI 不读配置**：GUI 写 `config.yaml:120` 并靠 `gui.py:5206-5209` 传 `--auto-lanes`，`main.py:4092-4097` 只读命令行；不修就会 GUI 显示 4、裸 CLI 按默认值跑。
7. **不应写 `model_cards.json`**：`slots.ocr`（`model_cards.json:2-4`）是全局默认卡，按书覆盖在 `output/logs/.engine_map_<slug>.json`（`gui.py:5165-5195`），生命周期与链配置不同；第一版写「save 同时写 config.yaml + model_cards.json」是越界。

8. **`max_lanes=0` 不是“关闭自动分发”**：`main.py:3630-3656` 只按主卡是否 auto 构建 `AutoDispatchEngine`，不看 `max_lanes`；`main.py:4242` 只在 `auto_lanes > 0` 时开多 lane。0 的真实语义是「auto 引擎仍按 `lane_order` 单本串行」。`gui.py:8176` 的“自动分发已关闭，引擎池不生效”是错误文案。
9. **自动分发池是“探测 N+1 补满 N”，不是“前 N 家分书、后面备份”**：`main.py:4251` 用 `max_lanes + 1` 建候选，`main.py:4265` 收满 `max_lanes` 家即 `break`；多探一家只在前面的候选不可用时补位。`gui.py:8171-8174` 的“后面的只作故障备份”不准确。
10. **`max_lanes` 的 CLI 读取位置有顺序要求**：`default_card` 在 `main.py:4109-4110` 才算出，而 `auto_lanes` 在 `main.py:4092-4098` 已解析；要“仅 auto 主卡读 config”，解析必须移到 `default_card` 之后，否则会把非 auto 批次也开成 lanes 模式。

## 9. 实施落点（2026-12-09）

| 现状条目 | 落地后 |
|---|---|
| §1-§7 的四段链事实 | 由 `core/ocr_chains.py` 的 `ChainConfig`/`ResolvedChains` 表达；CLI `main._create_ocr_router` 与批次池均消费它 |
| `xf-ocr` 在 lane_order 但逐页 | `ResolvedChains.inert` 标原因，GUI「生效预览」与体检「链路自洽」都显示 |
| `gui.py` 硬编码本地链 | `_local_ocr_ids()` 改读 `local_page_card_ids()`，缓存随保存失效 |
| 无前台入口的 fallback_order / 策略 | GUI「模型配置 → 引擎链管理」四页签一次保存；`_save_auto_dispatch` 保留签名做薄封装 |
| 体检 NOOP 误报 | `document_fallback_wait_seconds` 从 `_KNOWN_NOOP` 移除，测试同步更新 |
| 脚本硬编码集合 | `submission_recovery_report.py` 改引用 `RECOVERABLE_SUBMISSION_ENGINES`；`monitor_check` 的日志签名与 `smoke_xiaomi_engine` 固定卡保留并注明理由 |

验证：链相关测试 58 passed（切片 1）、切片 2 回归 161 passed、GUI 36 passed、体检 28 passed、全量 pytest 1346 passed / 3 skipped；完整 verify 仅因既有混合行尾失败（两文件 `git diff` 为空）。端到端保存→重读→解析顺序一致。

**结论**：第一版设计需重写——拆 `ChainConfig`/`ResolvedChains` 两层、取消双路径开关、写入只碰 `config.yaml`、GUI 增加 inert 与预览标注、先修体检 NOOP 冲突；第二轮再修正 `dispatch` 不截断、`max_lanes` 语义、池文案与 CLI 解析顺序。已写入 `design.md` / `prd.md` / `implement.md`。
