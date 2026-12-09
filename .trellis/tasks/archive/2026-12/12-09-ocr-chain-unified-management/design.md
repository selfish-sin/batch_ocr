# 设计：OCR 引擎链统一管理（重写版）

## 0. 为什么重写

第一版设计把运行时派生的「后置文档兜底链」塞进了静态 `ChainSpec`，还留了 `BATCH_OCR_CHAIN_SPEC=0` 双路径回退开关。前者会让 GUI 显示的链和 CLI 实际链必然漂移（主引擎在运行时才确定，`main.py:3611-3618,3653-3656`），后者会让 GUI 与 CLI 在不同开关状态下读不同源——两者都与「前后一致」目标冲突。本版按「静态配置 / 运行时解析」两层重建。

## 1. 两层模型（核心）

```text
config.yaml （持久化唯一源）
   │  load_chain_config()
   ▼
ChainConfig（不可变）：原始 fallback_order / dispatch_order / max_lanes /
                      enabled / mineru_fallback / ChainPolicy / diagnostics
   │  resolve_chains(cfg, primary_card_id, engine_map, cards)
   ▼
ResolvedChains（不可变）：dispatch / early_document / local_page /
                         post_document / inert / diagnostics
   ├── main._create_ocr_router → OCREngineRouter
   ├── 自动分发池 / run_auto_lanes
   ├── GUI「生效视图」
   └── health_report「链路自洽」
```

### ChainConfig（静态，只反映文件里写了什么）

| 字段 | 类型 | 来源键 |
|---|---|---|
| `fallback_order` | `tuple[str,...]` | `ocr.engines.fallback_order`（`config.yaml:101`） |
| `dispatch_order` | `tuple[str,...]` | `ocr.engines.auto_dispatch.lane_order`（`config.yaml:117`） |
| `max_lanes` | `int` | `ocr.engines.auto_dispatch.max_lanes`（`config.yaml:120`） |
| `enabled` | `dict[str,bool]` | `ocr.engines.<name>.enabled`（仅已存在的键：`config.yaml:8/10/13/51/65/74/84/95`） |
| `mineru_fallback` | `bool` | `ocr.engines.mineru.fallback`（`config.yaml:37`） |
| `policy` | `ChainPolicy` | `ocr.circuit_breaker.*`（`:128-137`）、`document_fallback_wait_seconds`（`:143`）、`document_fallback_min_pages`（`:147`）、`quality_gate.enabled`（`:154`） |
| `diagnostics` | `tuple[Diagnostic,...]` | 解析阶段生成（重复 id、非列表、退役短键等） |

### ResolvedChains（运行时，按当前主引擎解析）

| 字段 | 解析规则 | 证据 |
|---|---|---|
| `dispatch` | `dispatch_order` → 短名归一化 → 存在 `engine_map` → `engine.document_level=True` → 去重；**保留完整有序候选，不按 `max_lanes` 截断**；退役/本地/无适配器记入 `inert` | `main.py:3630-3656`、`core/engine_lanes.py:714-754` |
| `early_document` | `fallback_order` 中 `document_level=True` 且 `!= primary` 的引擎，按配置顺序 | `main.py:3694-3701` |
| `local_page` | `fallback_order` 中 `document_level=False` 且 `!= primary` 的引擎，按配置顺序；Rapid 缺则自动补 | `main.py:3683-3706`、`core/ocr_router.py:265-273` |
| `post_document` | 仅当 **primary 非文档级** 且 `mineru_fallback` 且 MinerU 已构建且 `!= primary` 时为 `(mineru,)`，否则空 | `main.py:3716-3724` |
| `inert` | 配置了但被跳过的项及原因（如 `xf-ocr` 在 `lane_order` 但 `document_level=False`） | `main.py:3644-3650` |
| `diagnostics` | 运行期额外问题（主引擎已在自己的兜底链里、等待参数被体检误标等） | — |

### 链条目结构（避免“ids 还是对象”含混）

`ResolvedChains` 的四段链统一返回 `tuple[ChainEntry, ...]`，`ChainEntry` 含：

| 字段 | 用途 |
|---|---|
| `card_id: str` | 配置/界面上的卡片 id（`somark-ocr`/`custom_1796122902`） |
| `engine_id: str` | 落库/统计用的引擎 id（`somark`/`unisound`） |
| `engine: Any | None` | 运行时引擎实例；GUI 预览模式为 `None` |
| `role: str` | `dispatch` / `early_document` / `local_page` / `post_document` |

另提供 `ids` 便捷属性给 GUI 展示；`main.py` 用 `(engine_id, engine)` 填 router，保持现有 `OCREngineRouter` 契约不变。

### 关键推论

- **`post_document` 绝不进 `ChainConfig`**：它依赖 `primary`，而 `primary` 受所选卡、auto 卡覆盖、缺 Key 回退共同影响（`main.py:3599-3618,3625-3662`）。静态写死必然漂移。
- **能力优先来自引擎实例，卡片级提示可覆盖 GUI 预览**：`document_level` 由适配器自身声明（`core/somark_cloud.py:277=True`、`core/xf_ocr_adapter.py:97=False`、`core/paddleocr_vl_cloud.py:280=True`、`core/unisound_async_adapter.py:332=True`）；`core/engine_lanes.py:714-727` 的 `auto_is_document_level(card_id, card, engine)` 支持传 `engine`，也支持只传 card——`AUTO_DOCUMENT_CARDS`（`core/engine_lanes.py:515-520`）已含 `somark-ocr`/`somark`/`u2-ocr`/`unisound`，`card_engine_id()`（`:563-580`）能把云知声自建卡归一到 `unisound`。因此 GUI 无 `engine_map` 时可调用同一函数做**带标注的预览**，不复制判定表；CLI 有实例时以实例为准。
- **`xf-ocr` 是当前“配了没生效”的活例**：`config.yaml:117` 写了它，`core/xf_ocr_adapter.py:97` 是逐页，被 `main.py:3648` 丢弃。新设计必须在 GUI 生效视图里明确标出，不能悄悄吞掉。

### 运行时语义修正（本轮代码复核新增）

1. **`max_lanes=0` 不是“关闭自动分发”**：`main.py:3630-3656` 只按主卡是否 auto 构建 `AutoDispatchEngine`，不看 `max_lanes`；`main.py:4242` 只在 `auto_lanes > 0` 时开多 lane。因此 0 的真实语义是「auto 引擎仍按 `lane_order` 顺序单本串行」。`gui.py:8176` 的“自动分发已关闭，引擎池不生效”是错误文案，新页必须改成“单本串行（仍按分发顺序选引擎）”，或明确禁止 0；本设计取“如实呈现”，不改运行语义。
2. **自动分发池不是“前 N 家分书、后面备份”**：`main.py:4251` 用 `max_lanes + 1` 建候选，但 `main.py:4265` 一旦收满 `max_lanes` 家就 `break`；多探的一家只在前面有不可用时补位。`gui.py:8171-8174` 的“后面的只作故障备份”不准确，新页改为“探测 N+1 个候选，补满 N 家即停”。
3. **`max_lanes` 的 CLI 优先级必须按主卡区分**：`main.py:4092-4098` 现在只看 `--auto-lanes`，默认 0。改为：`args.auto_lanes is not None` 时用命令行；否则仅当 `default_card in ("auto","auto-ocr")` 时读 `ChainConfig.max_lanes`；其他主卡保持 0。`default_card` 在 `main.py:4109-4110` 才算出，解析逻辑必须放在它之后，不能提前到 4092。
4. **`dispatch` 与 lane 池分开**：`ResolvedChains.dispatch` 保留完整候选给 `AutoDispatchEngine`（`core/auto_dispatch.py:184-205` 需要按序换家）；`core/engine_lanes.auto_pool_cards(dispatch, max_lanes)` 再截断成实际 lane 池。两者不能合成一个“截断后的 dispatch”，否则会丢掉故障换家能力。

### 运行时不可破坏的不变量（链改造不得改变）

- SoMark 页号 0 基、额度 1131 归 `quota_error` 并跨天恢复（`core/somark_cloud.py`、坑点 89/94）。
- 已向云端提交过（`submitted`/`submission_ids`）的书不再换第二家云端，缺口只走本地链（`main.py:2012-2020`、坑点 75）。
- 自动分发只有 0 产出才换下一家；部分成功不换家（`core/auto_dispatch.py:184-205`、坑点 73）。
- 文档级主引擎不挂后置文档兜底，auto 卡时 `post_document` 恒空（`main.py:3716-3724`、`CONTEXT.md:43`）。
- 本地逐页链只在文档级救援之后执行，顺序 `early → post → local`（`main.py:2011-2056`）。

## 2. 模块边界与契约

### `core/ocr_chains.py`（新增，唯一出口）

- `load_chain_config(config_path=None) -> ChainConfig`
- `resolve_chains(cfg: ChainConfig, *, primary_card_id: str | None, engine_map: dict, cards: dict) -> ResolvedChains`
- `save_chain_config(new: ChainConfig, config_path=None) -> SaveResult(ok, message, backup_path)`：内部与当前文件 diff，只写变化的键；不引入第二套 patch 类型，避免 GUI/CLI 对默认值理解不一致。
- `Diagnostic` / `InertEntry` / `ChainPolicy` / `KEY_MAP`（键路径 → 行正则 + 解析/序列化）

**读取契约**：缺字段走代码默认（与 `main.py:3334`、`core/engine_lanes.py:505-510` 同源），不要求用户迁移；`document_order`、卡 `extra.document_order`、短名别名（`"somark"→"somark-ocr"`、`"u2-ocr"→"unisound"` 等，`main.py:3634-3639,3673-3679`）在这里统一归一化。

**写入契约**：
- 只改 `config.yaml` 的已知键；逐行定位 `ocr.engines.*`，不整文件重写，保留注释与用户未提交改动。
- 写前：复制原文件到 `output/logs/config.backup_<stamp>.yaml`；`yaml.safe_load` 全量自检；确认目标键存在且新值符合类型。
- 写后：重新 `load_chain_config()` 校验 patch 生效；任一失败返回错误且文件字节不变（沿用 `gui.py:278-285` 的自检思路）。
- **不写** `model_cards.json` / `.env` / 按书 manifest（D4）。

**解析契约**：`engine_map` 由调用方构建后传入（`main.py:3407` 已有），GUI 没有 `engine_map` 时用 `core/engine_lanes.py` 的卡片能力提示做**近似预览**，并明确标注「预览：缺 Key/未构建时可能变化」；最终生效视图仍以 CLI 解析为准。

### 消费方改造

| 消费方 | 改造 |
|---|---|
| `main.py::_create_ocr_router` | 先用现有逻辑建 `engine_map` → 调 `resolve_chains()` → 用结果填 `fallback_engines` / `early_document_fallback` / `document_fallback` / 自动分发 `_auto_docs`；删掉 `main.py:3630-3706` 的重复拼链 |
| 自动分发池/批次分配 | `main.py:4242-4266` + `core/engine_lanes.py:740-754` 从 `ResolvedChains.dispatch` 取顺序；`max_lanes` 从 `ChainConfig` 读，CLI `--auto-lanes` 显式覆盖（修复裸 CLI 不生效） |
| `gui.py` | 新增「引擎链管理」页；`_local_ocr_ids()`（`gui.py:389-403`）改读 `ResolvedChains.local_page`；`_save_auto_dispatch`（`gui.py:226-290`）变薄封装调 `save_chain_config()`；保存后清缓存并刷新 `_refresh_conc_pool`/模型页 label |
| `scripts/health_report.py` | 新增「链路自洽」组，复用 `Diagnostic`/`InertEntry`；修掉 `document_fallback_wait_seconds` 的 NOOP 误报（`:48-52`，依据是 `main.py:1395-1410,2967,4135` 真实读取） |
| 脚本硬编码 | `submission_recovery_report.py:34`、`monitor_check.py:35/50/137` 等引用模块常量；`smoke_xiaomi_engine.py:32` 固定冒烟卡保留并注明理由 |

## 3. GUI 页面设计

「引擎链管理」页分三块，避免把运行时结果误当成可编辑配置：

1. **配置视图（可编辑）**：两条原始顺序（`fallback_order`、`lane_order`）用上下移动；`enabled` 只对**已存在键**给开关，其他卡显示「由卡片/Key 决定（无 enabled 开关）」；`mineru.fallback`、`max_lanes`、熔断三键、等待秒数、`document_fallback_min_pages`、质量门开关。
2. **生效视图（只读）**：四段链（dispatch / 前置文档 / 本地逐页 / 后置文档）+ `inert` 清单及原因；顶部注明「预览基于当前卡与 Key，实际批次以 CLI 解析为准」；特别标出「当前主引擎 X → 后置链为空/含 MinerU」的理由。
3. **保存与诊断**：保存前显示配置 diff 与 `Diagnostic` 列表（退役卡、重复 id、文档级误入逐页、`xf-ocr` 这类 inert）；保存走 `save_chain_config()`，失败弹错且配置不变。

布局约束：`gui.py` 已有「编辑分发池」弹窗（`gui.py:8182-8334`）与处理页摘要（`gui.py:2417-2433`），新页放模型配置 Tab，860px 窗口截图验收不溢出。

## 4. 兼容与迁移

- **expand**：新增模块与测试，旧读取路径保留但标记 deprecated，功能不变。
- **migrate**：`main.py:3630-3639,3665-3679`、`gui.py:226-290,389-403` 逐步委托新模块；`_save_auto_dispatch` 保留签名以不破 `tests/test_gui_auto_dispatch.py`。
- **contract**：删除 `main.py:3067` 的旧默认 `["xiaomi-ocr","paddleocr","rapid-ocr"]`，统一到模块默认；旧配置键只读兼容不删除。
- **一条 `fallback_order` 保持为唯一持久化顺序**：GUI 的两个链段落只是同一列表的过滤视图，保存时合并回单一列表（段内顺序保留），不引入第二份可写顺序。

## 5. 回退与风险

- 回退：git revert + `output/logs/config.backup_<stamp>.yaml` 原样恢复；**不做**双路径开关（D3）。
- 不改数据库 schema；不新增表；`.env`、判分/复核卡不动。
- 风险 1：`engine_map` 未构建时 GUI 预览与 CLI 可能不同——用「预览」标注与 inert 提示缓解，禁止把预览写成配置。
- 风险 2：`xf-ocr` 等 inert 项用户可能想保留——不删配置，只标原因。
- 风险 3：用户工作树有未提交改动——所有写入基于原文行式修改，绝不用 `git checkout/restore`。
- 风险 4：全量 pytest 1333 passed 是基线（`CONTEXT.md:2`），不得靠放宽断言制造绿色。

## 6. 关键取舍

- **取舍 1**：保存只写 `config.yaml`，不动 `model_cards.json`。理由：卡片是身份/能力，链是编排策略，生命周期不同；代价是 `slots.ocr` 默认卡仍在另一页改，已明确列入 Out of Scope。
- **取舍 2**：`fallback_order` 仍是一条列表，GUI 做过滤视图而非拆成两个写键。理由：保持 `tests/test_somark_fallback.py:59-64` 与现有配置兼容，避免双写漂移。
- **取舍 3**：`enabled` 只管已存在的键，不新增字段。理由：`xf-ocr`/云知声卡没有该键，凭空造开关会造成 GUI 显示可切、后端不读的假象。
- **取舍 4**：策略字段只收链级键，引擎内部 tune 不进前台。理由：那是单引擎行为，混进来会让「链管理」变成配置大杂烩且难验收；已在 PRD Out of Scope 显式列出。
