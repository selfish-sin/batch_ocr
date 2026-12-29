# 当前 CLI/Tkinter 运行回归契约

核对日期：2026-10-07。适用于现行 `main.py` + `core/`，具体问题记录见 `docs/quality-audit-2026-10-07.md`。这里记录已实现行为。

## 1. Scope / Trigger

修改 PDF 文本/OCR 分流、空白页维护、CLI/GUI 成品归属缓存、模型响应完整性、线程记账/熔断和本地冷启动时读取。

## 2. Signatures

- `extract_pdf_text_pages(pdf_path, min_chars=20) -> list[dict]`：元素有 `page_num`, `text`, `has_text`。
- `pdf_to_images(pdf_path, dpi=300, only_pages=None)`：逐次返回 `(page_num, ndarray)`，页码从1开始；单页渲染失败可能跳页。
- `_classify_pdf_pages(filepath, total_pages, force_ocr=False)`：返回 `(text_by_page, ocr_pages, reason, text_ratio, text_fallback)`。
- `repair_blank_error_pages(db, dpi=150)`：返回已修复的 `(file_id, page_num)` 列表。
- `run_recognize` 的 `force` 和 `force_ocr` 分别控制缓存重跑及硬识别；`run_output(..., force=False)` 只在 output=done、来源归属明确、页内容摘要及所有选中成品摘要一致时复用缓存。
- `output_target(output_dir, source, preferred=None)`：上下文管理器，返回 OutputTarget；`cached(pages, formats) -> bool`，`generate(pages, formats, options, progress_cb=None) -> dict`。
- `OCREngineRouter.share_worker_state(base)`：线程镜像共享账本与同主引擎熔断；`set_usage_context(file_id)` 切换线程归属，`take_usage() -> list[dict]` 原子 drain。
- `XiaomiOCREngine.available -> bool`（健康），`can_start -> bool`（可启动），`ensure_server() -> bool`（有界启动），`ocr_image(image) -> dict`（text/confidence/error_type）。

## 3. Contracts

- `has_text` 是直接走文本层的门槛，不能作为保存兜底文本的门槛。任何非空 text 都进入 text_fallback。
- 真空白页写 `done + blank_inferred`，不可见文字层短标题通过既有 `_blank_terminal_judge` 写 `pdf_text_fallback`，正文保留。
- 维护函数只处理限定的历史空结果错误页；按渲染器返回的真实页码写库。修复后仍有 pending/error 页，不可把全文件标 done。
- 重新进入识别或实际修复页时，output 标 pending；纯识别缓存命中保留已有 output 状态。即使只运行 recognize，下次 output 也必须生成新内容。
- 使用 `Database` 写接口；不直接修改生产 DB 来验证这些规则。
- CLI/GUI 的命名与发布共用 `core.output_identity.output_target`。普通名称被占用时追加规范化来源路径摘要；跨批次重跑保持同一名字。无归属旧成品不认作缓存、不覆盖。
- 输出目录 `.output-ownership/index.json` 为归属索引；同来源生成使用 OS 文件锁，索引分配/发布使用目录锁。生成先落 staging 临时目录，所选格式全部产出才发布；成品逐个原子替换，摘要索引最后更新。失败或中断后摘要不一致必重新生成。

## 4. Validation & Error Matrix

| 条件 | 必须发生的行为 |
|---|---|
| 短文本 <20 字符 | 可以进入 OCR 队列，但兜底表有原文 |
| 第1页渲染失败或只渲染第2页 | 返回页码仍是2，不能 enumerate 重编号 |
| 渲染全白、文字层有短标题 | 保留标题正文，不写纯空白 |
| 修复一页但另一页 pending | recognize 不得恢复 done |
| `--force-ocr` 或失败页续跑改变正文 | 旧 output=done 失效，生成的新产物包含新正文 |
| 无需重识别的缓存命中 | 仍允许复用输出 |
| 不同路径同名/无归属旧成品占名 | 稳定后缀隔离，不覆盖 |
| output=done 但正文/成品摘要不同 | 重新生成 |
| length / 非 stop / 清洗后空正文 | truncated_response / invalid_response / empty_response，失败记账 |
| 多次 drain / 同线程换书 | 无丢失/重复，保留原 file_id 与 token |
| 半开探针在途 | 其他线程兜底，primary_ok=False |
| 本地健康=False，三资产齐备且自动启动 | 允许进入 ocr_image；失败有界兜底 |
| 启动失败 / 慢启动仍活着 | 30s 冷却 / 不重复创建子进程 |

## 5. Good / Base / Bad Cases

- Good：不可见 `Chapter One` 的真实 PDF，has_text=False，text_fallback 有标题，空白复判保住正文。
- Base：真空白目标页正常修复；已完成文件正常命中识别和输出缓存。
- Bad：DB 为新 OCR 正文但 Markdown 仍是旧正文；即使进程正常退出也属于失败。

## 6. Tests Required

`tests/test_recognize_logic.py`：真实 PDF 文本提取的短标题用例；维护时真实第2页/隐藏标题/pending页；强制OCR和失败页续跑后 DB、MD 一致；维护修复使 output 阶段失效。不得只 mock `_classify_pdf_pages` 证明短标题修复完成。

只测本地输出的用例须 patch `core.generation.pipeline.load_struct_layers` 为 `[]`、`load_outline_cache` 为 `None`，避免真实 LLM 与生产缓存影响断言；真实 LLM 测试要单独运行。

`tests/test_output_identity.py` 覆盖独立批次/同批次/GUI 命名一致、旧成品保留、正文与成品摘要失效、三格式发布、部分格式失败、跨进程分配和同来源并发生成。

Xiaomi 非流式响应必须有 `finish_reason=stop` 且正文为非空字符串（清洗后也非空）。`length` 为 `truncated_response`，其他/缺失结束标记为 `invalid_response`；残文不得进入正文或标成功。错误账本保留响应 token 和 finish_reason，由 router 有界兜底，不用同一 token 上限反复请求。`tests/test_xiaomi_engine.py` 用 mock HTTP 锁正常、截断、空、坏 JSON/结构及真实 router 降级。

线程镜像调用 `share_worker_state` 共用 `_UsageState`；take_usage 必须原地 clear 共享记录，不能换成新列表。Rapid 记录入队就绑定 file_id；带线程标签的引擎账本在切换文件上下文前 drain 并绑定旧 file_id。上下文切换/drain/本地入队同锁，同一引擎去重 drain。`tests/test_router_worker_state.py` 锁重复 flush、多书/多线程的归属、token 保留与无重复/丢失。

镜像使用同一主引擎时共用 `_CircuitState` 和锁；半开探针在途时 primary_ok=False，其余请求走兜底。成功关闭，服务失败重新打开，内容拒绝/空响应释放探针但不计引擎故障。独立 Rapid 实例不共用主引擎熔断状态。测试以 Event 阻塞真实调用入口，验证同时只放行一个探针。

本地模型 `available` 仅健康探测；Xiaomi `can_start` 仅检查 auto_start、exe/model/mmproj 和启动失败冷却（30s）。router 正常链、fallback-only 与入口可用性检查接受健康或可启动引擎，GUI 不触发加载。ensure_server 只拉一个子进程，失败有界等待后兜底；仍活着的慢启动进程不重复创建。Xiaomi 推理使用实例锁，即使作为云主引擎的 fallback 也串行。`tests/test_xiaomi_engine.py` 锁冷启动/禁用/缺资产/失败/健康复用/慢启动及并发请求；Popen 和 HTTP 完全打桩。

## 7. Wrong vs Correct

```python
# Wrong: has_text=False 的短标题被丢；enumerate 把元组当图片并重编号。
if item["has_text"]:
    text_fallback[item["page_num"]] = item["text"]
for pn, img in enumerate(pdf_to_images(path), start=1):
    pass

# Correct: 阈值只决定分流；直接使用实际页码与图像。
if (item.get("text") or "").strip():
    text_fallback[item["page_num"]] = item["text"]
for pn, img in pdf_to_images(path, only_pages=targets):
    result = _blank_terminal_judge(img, pn, text_fallback)
```

## 8. Scenario: 模型配置生效性（GUI 显示 / 结构层缓存 / 事件可见性）

核对日期：2026-11-28。触发：用户反馈「前端填了没用、下拉仍是 CUSTOM」。防御的是「配置看似改了，运行却走老路」这一类静默失效。

### 1. Scope / Trigger
- 修改模型卡片显示名、工作槽位下拉、结构恢复层配置、outline 缓存 key 或 `[STATUS]` 结构分析字段时读取本节。

### 2. Signatures
- `gui.card_display_options(cards, pool_key="visual_cards", max_label=16) -> list[tuple[str, str]]`：`[(显示名, card_id)]`。
- `gui.slot_id_for_label(label_maps, slot_key, label) -> str`：从当前映射解析 card_id，未命中返回空串。
- `core.generation.providers.struct_signature(layers: list[LLMLayer]) -> str`：配置指纹（sha256）。
- `core.generation.polish.compute_cache_key(file_path, page_blocks, structure_signature="") -> str`：第三参可选，默认空串保持旧行为。
- `pipeline.generate` 的 `llm` stage 事件新增 `structure_source`（`cache|llm|none`）与 `active_models`（`名称(模型)` 列表，脱敏）。

### 3. Contracts
- 工作槽位 `slot_vars` 恒存 **card id**（slots / `--ocr-card` / manifest 契约）；Combobox 的 `textvariable` 用独立 label var + `{label: id}` 映射，选中后映射回 id 写入 `slot_vars`。
- 显示名取 `card.name or card.id`，重名追加 ` [id]` 后缀；改名后 `_render_card_pools()` 必须刷新映射。id 不在选项里（卡片删除）时保留原 id，不静默改选。
- **Gotcha（审查发现）**：`_render_card_pools()` 刷新时重建 `{label: id}` dict 对象，事件回调若用默认参数捕获初始 dict，卡片池增删后新增卡片会解析成空串、槽位静默不更新。解析必须走 `gui.slot_id_for_label(label_maps, slot_key, label)` 在运行时读当前映射，**不可捕获 dict 对象**。
- 缓存指纹只取 `base_url/model/temperature/reasoning_effort/max_tokens` 与层顺序；**绝不含 api_key**（不入缓存文件名/日志），也不含 `name`（改显示名不该失效缓存）。qpm/max_concurrent 只影响调度，不入指纹。
- 配置变化 → 签名变化 → 旧 outline 缓存不命中，下轮重输出真实调 LLM；内容变化仍按原规则失效。`--force` 语义不变。
- 测试替身（如 `[object()]` / `["L"]`）可能无 LLMLayer 属性：签名与 active_models 用 `getattr` 容错；但测试里两次 generate 必须处于同一 patch 作用域，否则第二次读真实配置、`cache_hit` 按设计变 False。

### 4. Validation & Error Matrix
| 条件 | 必须发生的行为 |
|---|---|
| 编辑卡片显示名 | 下拉立即显示新名；`slots.ocr` 与 `--ocr-card` 仍是 id |
| 换结构层模型/端点/温度/max_tokens/层顺序 | key 变，旧缓存不命中 |
| 仅改 api_key 或 name | key 不变（无谓失效要避免；Key 不泄露） |
| 缓存命中 | `structure_source=cache`，本轮零 LLM 调用 |
| 未配结构层 / `structure=none` | `structure_source=none`，降级切章 |
| 无头 Tk 选中显示名 | `slot_vars` 写入对应 id，落盘 `slots` 仍是 id |

### 5. Good / Base / Bad Cases
- Good：自定义卡改名 `u2-ocr` 后下拉显示它，槽位仍写 `custom_<ts>`，子进程拿到正确 id。
- Base：同配置、同内容纯重输出命中 outline 缓存，零 LLM 调用。
- Bad：换模型后仍命中旧 outline —— 成品章节沿用旧模型的判断，用户完全看不到差异。

### 6. Tests Required
- `tests/test_gui_slot_labels.py`：显示名/id 回退、重名后缀、id 保真；映射刷新后新增卡片仍能解析（闭包缺陷回归）。
- `tests/generation/test_structure_signature.py`：逐字段断言 key 变化、api_key/name 不进 hash、占位对象不崩。
- `tests/generation/test_structure_visibility.py`：`report` 与 `llm` 事件的 source/models；缓存命中、无层、none 三态。
- `tests/generation/test_render_report.py`：缓存命中用例须在同 patch 内跑两次（配置一致）。

### 7. Wrong vs Correct
```python
# Wrong 1: 下拉直接显示 id；缓存 key 只看内容 → 换模型仍命中旧 outline。
values = [c["id"] for c in cards["visual_cards"]]
cache_key = compute_cache_key(file_path, blocks)

# Wrong 2: 事件回调捕获初始映射对象；卡片池刷新后新增卡片选中无效。
def _on_selected(e, m=label2id):                 # m 永不更新
    cid = m.get(label_var.get(), "")

# Correct: 显示名与存储 id 分离；映射运行时查；指纹入 key；事件带来源与生效层。
options = card_display_options(cards)            # [(label, id)]
cid = slot_id_for_label(self.slot_label_maps, k, lv.get())  # 运行时读当前映射
var.set(cid)                                     # slot_vars 仍存 id
cache_key = compute_cache_key(file_path, blocks, struct_signature(layers))
_emit(cb, {"stage": "llm", "structure_source": "llm",
           "active_models": ["我的模型(model-a)"]})
```

## 9. Scenario: OCR 吞吐止损与文档级引擎扩展（2026-12-01）

### 1. Scope / Trigger

- 修改自动分发池（含新增云卡）、逐页并发默认值、识别 0 页门禁、文档级适配器（PaddleOCR-VL / SoMark）或 Jev 判分时读本节。
- 目标：避免「整本 0 页却进生成阶段」「DeepSeek 复读拖成最慢 lane」，并让新文档级引擎能按 `lane_order` 进入自动分发池。

### 2. Signatures

- `core.openai_compat_ocr.is_degenerate_output(text: str) -> bool`
- `OCREngineRouter.demote_primary_for_book() -> None` / `clear_book_demotion() -> None`
- `OCREngineRouter._CircuitState`：新增 `degenerate_in_book: int`、`book_demoted: bool`
- `main.default_ocr_workers_for_primary(primary_engine_id, primary_engine=None) -> int`
- `PaddleVLEngine.ocr_document(filepath, page_nums, assets_dir=None) -> dict`
- `SoMarkEngine.ocr_document(filepath, page_nums, assets_dir=None) -> dict`
- `JevJudgeClient.score(image, text, category="text", threshold=None) -> dict`
- `JevJudgeClient.score_best(image, candidates, category="text") -> dict`
- `core.ocr_judge.judge_settings(cards) -> dict` / `build_judge_client(cards, api_key_env=None)`
- `core.engine_lanes.auto_pool_candidates(cards=None) -> tuple[str, ...]` / `auto_pool_cards(order=None, max_lanes=4, cards=None) -> List[str]`
- `core.engine_lanes.card_engine_id(card: Any) -> str`（显式 `extra.engine` 优先，云知声按端点推断）/ `is_unisound_endpoint(base_url: Any) -> bool`
- `core.engine_lanes.auto_is_document_level(card_id, card=None, engine=None) -> bool` / `auto_lane_page_cap(card_id, card=None, engine=None) -> int` / `primary_card_problem(card_id, built_ids, card=None)`
- `core.unisound_async_adapter.normalize_base_url(base_url: str) -> str` / `normalize_model(model: str) -> str` / `endpoint_urls(base_url: str) -> Tuple[str, str]`
- `model_cards.json -> judge_cards[]`：`id/name/base_url/model_id/api_key_env/enabled/extra.threshold/extra.category`

### 3. Contracts

- **DeepSeek 退化**：`finish_reason` 为 `length` 或 `stop` 时都先调 `is_degenerate_output`；命中返回 `error_type="degenerate_output"`，不再报 `output_truncated`。`degenerate_output` 计入 `quality_fails`，**不增加** `fail_count`。
- **整本降级**：router 在本书内累计 3 页 `degenerate_output` 后置 `book_demoted=True`；后续页跳过主引擎，返回 `primary_error_type="book_demoted"`。`run_recognize` 在书开始、正常结束、异常结束都调 `clear_book_demotion()`；成功页会清零连续退化计数。
- **0 页门禁**：`run_workflow.do` 在 `run_recognize` 返回且无 `fatal_error` 后查 `db.get_done_pages(fid)`；为空则标 `error`、写日志、跳过 output（同步与 `output_pool` 分支都适用）。
- **自动分发池**：默认 `AUTO_POOL_ORDER` = `mineru-ocr → paddleocr-vl-1.6 → somark-ocr → xf-ocr`；`auto_pool_candidates()` 按「有真实适配器 + 非退役 + 非本地/编排层」动态发现新增云卡。`lane_order` 是 GUI 与 `main._create_ocr_router` 的唯一生效源，`document_order` 仅旧配置兼容；`modelbest-ocr`、`deepseek-ocr` 仍在 `RETIRED_CARDS` 中硬过滤，旧配置也无法拉回。DeepSeek 与 ModelBest 卡片均已删除，不再补回。
- **新文档级卡**：`paddleocr-vl-1.6`、`somark-ocr` 默认进 `AUTO_POOL_ORDER` / `lane_order`，可在 GUI 自动分发池勾选/排序；SoMark 另按用户要求进入 `fallback_order` 第一项，装配成 router 的 `early_document_fallbacks`（小米前整批救援），不进 `_fallbacks` 逐页链。Token 只读 `.env` 的 `PADDLE_AISTUDIO_TOKEN` / `SOMARK_API_KEY`；GUI 卡 Key 映射必须指向同名变量。
- **云知声后期自建卡**：`card_engine_id()` 对 Base URL 主机名为 `unisound.com`/`*.unisound.com`（`is_unisound_endpoint()`，非子串匹配）或 `extra.ocr_api=unisound_async` 的卡推断为 `unisound`（无需手写 `extra.engine`）；`extra_engines` 读卡片 `api_key_env` / `qpm` / 超时，`main._create_ocr_router` 把自定义卡 id 注册进 `engine_map`，`u2-ocr` 也是 `unisound` 别名。`normalize_model()` 把 U2-OCR/u2/u2_ocr/u2ocr 归一为官方文档 model `u2-ocr`（显式指定的其他模型如 `u2-flash`/`u2-med` 原样保留；2026-12-09 前错误地统一归一为 `u2-flash`），`normalize_base_url()` 去尾段 `/v1`；`base_resp.status_code=100110`（5 小时使用上限）归 `quota_error` 走 1800s 冷却，不得按 HTTP 403 误判 `auth_error` 永久判死。GUI 探针必须走 `endpoint_urls()`（返回 `root+UPLOAD_PATH`/`root+TASK_PATH`，均带 `/v1`），不得自拼路径。Key 只从 `.env` 读（卡片变量为空时回落 `U2OCR_API_KEY`），卡片 `api_key` 恒空。云知声属文档级：`auto_lane_page_cap` 对 `u2-ocr`/`unisound` 及端点绑定卡（传 `card=` 或已建 `engine.document_level`）返回 0。多张卡绑同一引擎时 `auto_pool_candidates` 只保留先出现的一张并告警（引擎实例唯一）。
- **PaddleOCR-VL**：25 页/块；`state=failed` 且错误含 500/503/504 时重提（退避 2/4/8/16/32s）；结果 `layoutParsingResults[]` 按块内顺序映射；401/403 立即停。
- **SoMark**：≤300 页/块；`pages[].page_num` 是 **0 基**，`orig = chunk_pages[page_num]`；1108/1123 报 `quota_error`，不静默换本地；同步超时/大文件走异步。
- **SoMark 免费预算与 1131（2026-12-29 修正坑点 94）**：官方免费上限是 **500 页/日 + 2000 页/月双上限**；`code=1131 今日免费额度不足` 真实含义常为「剩余免费页数不够本块页数」（尤其月度上限将尽时），**不等于今日已清零、也不一定次日零点恢复**。切块前先调 `SoMarkClient.usage()`（`POST /usage` 表单 `api_key`，零解析消耗）取 `remaining_free_pages_today` 与 `remaining_free_pages_this_month` 较小值作 `budget`：预算 0 → 午夜冷却、剩余块写 `quota_error` 不上传；`0 < budget < 块页数` → 块切到 `budget` 页，超出页写 `quota_partial_skip:`（不在 `_PERMANENT_ERROR_TYPES` 内）并推后兜底。运行中遇 1131 复查 `/usage`：预算仍 >0 → 不整日锁死、不 `_mark_failure`，当前块写 `quota_partial_skip` 继续；预算 =0 → 午夜冷却；`/usage` 查询失败（`budget=None`）→ 只冷却 300s、写 `quota_partial_skip` 并 break，不锁午夜。1108/1123 仍照旧整日额度冷却。
- **结构性暂缓逐页短路**：`early_document_fallbacks` 非空且 router 返回 `document_fallback_needed` 且 `not local_chain_failed` 时，`main._ocr_worker` **禁止** `increment_page_retry` 与 `sleep(0.5)`：若 `early_document_fallbacks` 中仍有不在 `_tried_doc` 且 `available` 的引擎 → 直接 break 交 2.7 整批救援；否则直接调一次 `worker_ocr.ocr_fallback_only(im)`，成功即 `ok=True, error_msg=None` 返回（不经 `_fb`），失败 break。无 `early_document_fallbacks` 的逐页主引擎瞬时错误仍保留原 `max_retries` 重试。
- **降级事件只报主引擎（`notify_degrade`）**：`_document_ocr_pages` / `_apply_document_pages` 参数 `notify_degrade=True` 仅给主引擎（2.5 `ocr.primary`）；三处兜底调用点（`_try_document_chain`、2.6 无逐页接口分支、`_rescue_with_document_fallback`）必须传 `notify_degrade=False`——兜底引擎自身 `quota_error` / 0 成功只影响后续链补漏，不得写 DB `云端解析降级` WARN 或发 `[EVENT] ocr_degraded` 触发桌面 `must_act`。页错误前缀全为 `empty`/`empty_result`/`quota_partial_skip` 时打 INFO（`云端未出 N 页…转后续兜底`），不打「部分页失败」WARNING。GUI `ocr_degraded` 文案须说明缺页正由后续兜底补漏、页数齐全一般无需重跑。
- **Unisound `wait()` 失败文案**：`_FAILED_STATES` 抛错保留 `任务失败 status=...` 前缀，详情取 `error`/`error_msg`/`message`/`task.error` 或非 success 的 `base_resp.status_msg`；无详情写 `（云端未返回失败原因）`（实测 status=Failed 时 base_msg 仍回 success），**禁止拼 `_raw` JSON 截断**；`classify_task_failure(last)` 仍传完整 dict 分类。
- **Jev**：只接受块级图 + 块级文本；图片长边 >2000 或像素 >2,000,000 或文本 >6000 字直接 `JevInputError`，不发请求。整页图 + 整页文本会把 `}}}` 误选，禁用。
- **Jev 管理**：GUI 独立「决策」页签（模型页有「打开决策页」入口）读写 `model_cards.json -> judge_cards`；启停、阈值（0~1）、Base URL/模型/Key 环境变量可编辑，Key 只写 `.env`。测试按钮走真实 `score`；脚本 `scripts/jev_score.py` 复用同一卡片配置。**2026-12-04 起**：① `judge_card()` 取第一张启用的**非 page-review** 卡，GUI「设为当前」= 移到列表首位，不改 core 取值契约；② 模型 ID 可下拉可手输，`list_models()` 走 OpenAI 兼容 `GET /v1/models` + `data[].id`，失败带 `error_type` 且不改已有卡；③ `extra.mode=jev|generic`（默认 jev 保持 ModelBest 行为；generic 用标准 messages + 严格 JSON `prob_yes`，缺字段抛 `invalid_response`，禁止静默 0 分）；④ 同页签管理 `page-review` 卡，`core.page_review.review_settings(config, cards)` 优先读卡、缺键回落 `ocr.page_review`，GUI 永不写 config.yaml；唯一例外是 `enabled`——旧配置显式写过 `ocr.page_review.enabled` 时以 config 为准，防止新卡默认 True 把用户已关掉的复核偷偷打开。
- **SoMark 域名**：本机 Key 在 `https://somark.cn/api/v1` 返回 code 0，在 `somark.ai` 返回 1107；默认/卡片使用 `.cn`，换账号时以 `/usage` 实测为准。
- **页级并发**：未显式给 `--ocr-workers` 且 config 为 0 时，云端逐页引擎默认 2；本地、文档级、编排层默认 1。显式 CLI/Config 仍优先。
- **本地 PaddleOCR**：`paddleocr` 从 `model_cards.json` 删除并加入 `removed_builtins`；`engines.paddleocr.enabled: false`。源码保留（C 级禁删）。`fallback_order` / `_DEFAULT_FALLBACK_ORDER` 现为 `somark-ocr → xiaomi-ocr → rapid-ocr`；其中 SoMark 是文档级前置替代，真正的逐页链仍是 `xiaomi-ocr → rapid-ocr`。

### 4. Validation & Error Matrix

| 条件 | 必须发生 |
|---|---|
| DeepSeek 返回 16k 字 `}}}`，finish=length | `degenerate_output`；走兜底；不报「max_tokens 截断」 |
| 同书连续 3 页退化 | 第 4 页起 `primary_error_type=book_demoted`，主引擎调用次数不再增长 |
| 下一本书开始 | `clear_book_demotion` 清位，主引擎重新获得机会 |
| 识别 0 done 页 | 文件标 error，消息含「识别阶段 0 页产出」，不调 `run_output` |
| 旧 lane_order 含 modelbest/deepseek | `auto_pool_cards` / `ready_auto_pool` 过滤掉 |
| 手动选 `paddleocr-vl-1.6` / `somark-ocr` | 走文档级分支；写入 `lane_order` 时也可进入自动分发池 |
| GUI 编辑分发池勾选新增云卡并保存 | `config.yaml.lane_order` 生效；`AutoDispatchEngine` 与 GUI 摘要同顺序显示；缺 Key/冷却的运行期跳过 |
| 后期新增云知声卡（Base URL 含 unisound.com，无 `extra.engine`） | `auto_pool_candidates()` 列出卡片 id；`main` 把该 id 注册到 `unisound`；写入 `lane_order` 后 `AutoDispatchEngine` 落到 unisound |
| 云知声卡片 `model_id=U2-OCR` / Base URL 带 `/v1` | 实际 model=`u2-ocr`、base_url 无尾段 `/v1`；GUI 探针与真实适配器同口径（都请求 `/v1/files/upload`） |
| 云知声返回 `403 / 100110`（5 小时上限） | `quota_error`、1800s 冷却，`_fatal_error` 保持 None；不得永久判死或移出自动分发池 |
| 云知声卡缺 Key（`.env` 无变量） | `primary_card_problem` 返回 `not_built`（告警降级），不得报 `no_adapter` 硬失败 |
| 两张卡都绑 unisound | 自动池只留先出现的一张并告警；构建日志说明其余卡不生效 |
| SoMark 返回 page_num=0 | 映射到块内第一页 |
| SoMark 返回 1108/1123 | `quota_error`，不静默降级 |
| Jev 收到 2200×3000 整页图 | 客户端拒绝，不发请求 |
| 未显式 `--ocr-workers`，主引擎 xf | 页级并发 2；主引擎 xiaomi/mineru → 1 |

### 5. Good / Base / Bad Cases

- Good：DeepSeek 第 30 页复读 → 该页兜底；第 4 页起整本降级；书结束清位，下一本正常。
- Base：正常 DeepSeek 页 finish=stop、文本非退化 → 正常返回；`ocr_workers` 显式 1 仍为 1。
- Bad：ModelBest 领走 215 页、识别 0 页仍进 output → 只在生成阶段报 `page_blocks 为空`（已由 0 页门禁阻断）。
- Bad：SoMark `page_num=0` 直接当原书第 0 页 → 整本错一页（适配器必须先 `+1` 映射）。
- Bad：把整页图喂 Jev 做 `score_best` → `}}}` 被选中（实测 0.006 vs 0.00028）。

### 6. Tests Required

- `tests/test_openai_compat_degenerate.py`：正常页/表格 False；真实复读夹具 True；引擎返回 `degenerate_output`。
- `tests/test_ocr_router_demote.py`：3 次退化后跳过主引擎；清位恢复；`fail_count` 不增长；镜像共享 `book_demoted`。
- `tests/test_recognize_zero_pages.py`：0 done 页不调用 `run_output` / `output_pool`；有 done 页放行。
- `tests/test_engine_lanes.py`：自动池不含 modelbest/deepseek；新卡在 `ADAPTER_CARDS` 但不在池。
- `tests/test_paddleocr_vl_cloud.py`：25 页切块、失败重试、页映射、无 Token。
- `tests/test_somark_cloud.py`：0 基映射、blocks 拼接、1108/1123、超时转异步、300 页切块。
- `tests/test_ocr_judge.py`：评分解析、整页/超长文本拒绝、`score_best` 选最高分、`judge_cards` 阈值/端点读取。
- `tests/test_gui_card_keys.py`：决策卡明文 Key 搬进 `.env` 并清空卡片。

### 7. Wrong vs Correct

```python
# Wrong: 识别后不看 done 页，直接进 output；SoMark 把 0 基页码当原书页号。
if not stats.get("fatal_error"):
    run_output(db, fp, output_dir)
orig = page["page_num"]

# Correct: 0 页硬门禁；0 基页码先映射到块内页。
if not db.get_done_pages(fid):
    db.update_file_status(fid, "error", error_msg="识别阶段 0 页产出")
    break
orig = chunk_pages[page["page_num"]]
```

## 9. Jev 块级质量抽查（2026-12-03）

### 9.1 Scope / Trigger
- 修改 `ocr.judge` 开关、逐页 OCR 成功路径、Jev 判分落库或 GUI 抽查摘要时读取。

### 9.2 Signatures
- `core.jev_sampling.judge_config(config) -> {enabled, sample_rate, max_blocks_per_book}`：缺键默认关/0.05/20；代码只读，不写 config.yaml。
- `sample_blocks(words, rate, cap, rng=None) -> list[{text, bbox}]`；`crop_block(img, bbox) -> PNG bytes`（PIL/numpy/bytes/路径）；`judge_and_store(client, db, fid, pn, words, img, rate, cap, category, rng) -> {scored, low, errors, sampled}`。
- `Database.add_judge_score(...)` / `judge_summary(file_id=None)`；新表 `ocr_judge_scores`，不进 pages 表。
- `main._emit_jev_summary(filename, stat)` 发 `[EVENT] jev_summary {file, scored, low, errors}`。

### 9.3 Contracts
- 只对**逐页 OCR 成功且有 bbox** 的块抽查；文档级云端 `words=[]` 天然跳过。
- 默认 `enabled=false`，零 Jev 调用；每本预算 `max_blocks_per_book` 按 `sampled` 扣（含判分失败块），并发下加锁。
- 低分阈值 `prob_yes<0.5` 仅提示「建议复核」；不改页状态、不触发兜底重跑、不改 `OUTPUT_RULES_VERSION`。
- 缺 Key/网络/限流/裁块失败只 WARN，OCR 照常 done；Jev 绝不成为质量门。
- 不修改用户本地 `config.yaml` / `model_cards.json`；卡片仍只从 `judge_cards` 读，Key 只进 `.env`。

### 9.4 Tests Required
- `tests/test_jev_sampling.py`：默认关、抽样过滤/每本上限、裁块夹紧、落库汇总、失败隔离。
- `tests/test_judge_tab.py`：摘要文案与结算快照深拷，避免下一批 live 统计覆盖历史。
- 真实路径至少 1 次：用已入库 `words[].bbox` + 源 PDF 渲染裁块，确认 `ocr_judge_scores` 可读。

## 10. Scenario: 生成吞吐、结构预算与队列可观测（2026-12-05）

### 10.1 Scope / Trigger
- 修改 `batch.output_workers`、`OutputPool`、`GenerateOptions` 预算、结构层共享限流或错误冷却时读取。

### 10.2 Signatures
- `GenerateOptions(generation_budget_sec=300.0, layer_cooldown_sec=1800.0)`；`<=0` 关闭对应能力。
- `LLMCascade(..., deadline=None, cooldown_sec=1800.0)`；`BUDGET_ERROR_TYPE="generation_budget_exceeded"`。
- `core.generation.providers._SharedLimiter` / `_shared_limiter(layer)` / `_reset_shared_state()`。
- `core.engine_lanes.OutputPool.pending`；`main._output_workers(config)`。

### 10.3 Contracts
- 生成预算从 `pipeline.generate()` 入口计时，贯穿 ④ 的全部重试/层降级；到点后零新增请求、当前结果作废，按既有 `llm_degraded` 路径出书。`llm_budget(start|exhausted)` 与 `report["generation_budget"]` 必须可见；`exhausted` 事件的 `budget_sec` 必须是整本预算（默认 300），`elapsed_sec` 必须从 `generate()` 入口起算，不得用 cascade 创建后的剩余值（否则预处理超过预算会报 0/负数）。缓存命中 / `structure=none` / 无结构层不发预算事件。
- 出书并发默认 2（`batch.output_workers`，显式 1 严格串行）；只影响 `OutputPool`，不改识别 lane 与账号闸门。`OutputPool.pending` 是排队+在跑本数，成功/异常/submit 失败都要归还；投递时发 `[EVENT] output_queue`，只展示不改状态。
- 结构层共享限流按 `base_url.rstrip("/") + model` 进程级共用；同键不同 `qpm/max_concurrent` 取更保守值，**只收紧同一个对象、绝不替换对象**，否则已持有旧引用的 cascade 会脱闸。注册表不含 api_key/name，不进日志与缓存 key。
- 结构层 `quota_error/auth_error/missing_api_key` 冷却默认 1800s；键为 `(base_url, model, bool(api_key))`，补 Key 后旧冷却自然失效。冷却期跳过 HTTP 请求但仍写 usage、发 `llm_layer(skip, reason=cooldown, cooldown_remaining_sec=...)`，上层照常降级；`network_error/timeout/json_parse_error` 不写冷却。

### 10.4 Validation & Error Matrix
| 条件 | 必须发生 |
|---|---|
| 预算已过再调 `chat_json` | 零 HTTP 请求，返回 `generation_budget_exceeded`，发一次 `llm_budget(exhausted)` |
| 请求在途到预算 | 不重试、不切下一层，直接降级出书 |
| 两个 cascade 同端点同模型 | 共用同一个 limiter 对象；后到的更保守限额只收紧旧对象 |
| 同层 quota_error 后第二本书 | 冷却期零请求，skip 事件带剩余秒数；冷却过期恢复 |
| `submit` 抛异常或任务抛异常 | `OutputPool.pending` 不泄漏 |
| `batch.output_workers: 1` | `OutputPool` 严格串行；默认值 2 |

### 10.5 Tests Required
- `tests/generation/test_providers.py`：预算零请求/在途截断、共享对象收紧、冷却跳过与过期恢复、瞬态错误不冷却。
- `tests/generation/test_structure_visibility.py`：预算报告与缓存命中不误报。
- `tests/test_engine_lanes.py`：`OutputPool.pending` 成功/异常/submit 失败计数。
- `tests/test_batch_parallel.py`：`output_workers` 默认值与串行覆盖。

## 11. Scenario: OCR 引擎链单一出口（2026-12-09）

### 11.1 Scope / Trigger
- 修改 `config.yaml` 的 `ocr.engines.fallback_order` / `auto_dispatch.lane_order` / `max_lanes` / `mineru.fallback` / `ocr.circuit_breaker` / `document_fallback_wait_seconds` / `document_fallback_min_pages` / `quality_gate.enabled`，或改 GUI「引擎链管理」页、`main._create_ocr_router` 的链装配、`scripts/health_report.py` 的链路检查时读取本节。
- 防御的是「配置看似改了、运行却走老路」与「GUI 与 CLI 各自拼链」两类静默失效。

### 11.2 Signatures
- `core.ocr_chains.load_chain_config(config_path=None) -> ChainConfig`
- `core.ocr_chains.chain_config_from_mapping(ocr_eng_cfg, *, circuit_breaker_cfg=None, document_fallback_wait_seconds=None, quality_gate_enabled=None) -> ChainConfig`（调用方已持有配置字典时走这里，**不得强制读磁盘**，否则按书 router/单测会被真实 config.yaml 覆盖）
- `core.ocr_chains.resolve_chains(cfg, *, primary_card_id=None, primary_engine=None, engine_map=None, cards=None) -> ResolvedChains`
- `core.ocr_chains.save_chain_config(new: ChainConfig, config_path=None) -> SaveResult(ok, message, backup_path)`
- `core.ocr_chains.local_page_card_ids(cfg=None, *, cards=None) -> tuple[str,...]`（GUI `_local_ocr_ids()` 的单一来源）
- `core.ocr_chains.RECOVERABLE_SUBMISSION_ENGINES`（`submission_recovery_report.py` 引用）

### 11.3 Contracts
- `ChainConfig` 只含**持久化内容**：`fallback_order` / `dispatch_order` / `max_lanes` / `enabled` / `mineru_fallback` / `policy` / `diagnostics`。**后置文档兜底链是运行时派生**（依赖 primary 是否 `document_level` 与 `mineru.fallback`，`main.py:3721-3724`），绝不写进 `ChainConfig`。
- `ResolvedChains` 四段链统一为 `tuple[ChainEntry(card_id, engine_id, engine, role),...]`；`ids(chain)` 返回**卡片 id**，`engine_id` 单独取用（落库/统计口径）。`inert` 列「配了但没生效」的项及原因（`xf-ocr` 写在 `lane_order` 但 `document_level=False` 是现存实例）。
- `dispatch` 是**完整有序候选**，不按 `max_lanes` 截断——`AutoDispatchEngine` 需要按序换家；真正 lane 池由 `auto_pool_cards(dispatch, max_lanes)` 截断。`max_lanes=0` 是**单本串行**（仍按 `lane_order` 选引擎），不是关闭自动分发；池构建是「探测 `max_lanes+1` 候选、补满 `max_lanes` 家即停」（`main.py:4251/4265`）。
- 能力判定优先用引擎实例 `engine.document_level`（`core/engine_lanes.auto_is_document_level(card_id, card, engine)`），GUI 无实例时只传 card 进入**预览模式**，必须标注「实际批次以 CLI 解析为准」。
- `enabled` 只管理**配置里已存在的键**（`config.yaml:8/10/13/51/65/74/84/95`）；`xf-ocr`、云知声卡没有该键，不凭空造开关。
- 写入只碰 `config.yaml` 已知键：备份到 `output/logs/config.backup_<stamp>.yaml` → 行式改写保留注释 → `yaml.safe_load` 自检 → 写后校验；失败返回错误且文件字节不变；不写 `model_cards.json`/`.env`/按书 manifest。
- CLI `--auto-lanes` 显式优先；否则**仅当主卡为 auto/auto-ocr** 时读 `ChainConfig.max_lanes`（解析必须放在 `default_card` 算出之后，`main.py:4109-4110`），其他主卡保持 0。

### 11.4 Validation & Error Matrix
| 条件 | 必须发生 |
|---|---|
| `fallback_order` 含文档级卡 | 进 `early_document`（前置救援），**不进** router 逐页链 |
| 主卡=Xiaomi 且 `fallback_order` 也含 Xiaomi | 主卡自身进 `inert`（`main.py:3684` 语义），逐页链只剩 Rapid |
| `lane_order` 含 `xf-ocr`（逐页） | 不进 `dispatch`；`inert` 标「逐页/本地引擎，不能进自动分发链」 |
| 主卡是文档级 / auto | `post_document` 恒空（避免整本双倍计费） |
| `max_lanes=0` | `dispatch` 仍完整；lane 池至少 1 家，文案为「单本串行」 |
| 写盘目标键缺失 / YAML 自检失败 / 写后校验不符 | `SaveResult(ok=False)`，目标文件逐字节不变，返回错误串给 GUI 弹窗 |
| 配置字典传入 `_create_ocr_router` | 用 `chain_config_from_mapping`，**不得**被磁盘 config.yaml 覆盖 |

### 11.5 Good / Base / Bad Cases
- Good：用户在 GUI 调 SoMark 到救援链首位 → 保存 → 下一批 CLI 日志显示 `Fallback 前置文档替代 somark 已就绪（排在 Xiaomi 之前）`。
- Base：`lane_order` 保持默认四家，体检「链路自洽」返回 OK 摘要。
- Bad：GUI 显示 4 家参与但 CLI 只读 `document_order` 跑 1 家（旧坑）；或体检把 `document_fallback_wait_seconds` 报成「已知无作用」（2026-12-09 已修，`main.py:1403/2967/4135` 真实读取）。

### 11.6 Tests Required
- `tests/test_ocr_chains.py`：四段链顺序、`xf-ocr` inert、`max_lanes=0` 不截断 dispatch、预览模式、写盘失败文件字节不变、不写 `model_cards.json`。
- `tests/test_somark_fallback.py` / `test_auto_dispatch.py` / `test_main_engine_selection.py`：主引擎装配与兜底链未被改造破坏。
- `tests/test_health_report.py`：`check_chain_consistency` 对 inert 项报 WARN、正常链报 OK；`document_fallback_wait_seconds` 不再进 NOOP 断言。
- `tests/test_gui_auto_dispatch.py`：`_save_auto_dispatch` 薄封装仍只改两行并保留注释。

### 11.7 Wrong vs Correct
```python
# Wrong: GUI 与 CLI 各自读配置拼链；后置链写进静态配置。
fallback = cfg["ocr"]["fallback_order"]          # 路径写错，永远回落硬编码
post = ["mineru"] if cfg["mineru"]["fallback"] else []   # 忽略 primary，文档级主引擎会双倍计费

# Correct: 单一出口，静态配置与运行时派生分离。
cfg = load_chain_config()
resolved = resolve_chains(cfg, primary_card_id=card_id, primary_engine=primary,
                          engine_map=engine_map, cards=cards)
early = resolved.ids("early_document")
local = resolved.ids("local_page")
post = resolved.ids("post_document")   # primary 文档级时恒空
```
