# batch_ocr v2 重构执行计划（重整版）

> 制定 2026-08-16 | 仓库 `D:\projects\batch_ocr` | 行号为制定日快照，漂移用符号名（codegraph/grep）重新定位。
> 本版在原计划基础上：① 校准现状数字/行号（已用 AST + sqlite 精确核对）；② 补入「确定性质检门 + 自动重试回路 + 硬交付线」（堵 no_chapters 漏洞、坏结果不放过）；③ 质量信息走前端日志呈现，不单独写报告文件。

## 0. 执行者须知

1. 必读：`CONTEXT.md`、`AGENTS.md`、`.trellis/spec/backend/`。
2. 硬约定：SQLite WAL，所有写走 `Database._exec`，改 schema 必加 `_migrate_tables`；引擎/LLM 错误一律返回 `error_type`（`missing_api_key`/`rate_limited`/`network_error`/`sensitive_content`/`quota_error`/…）不裸抛；常量单点定义；注释中文说「为什么」；API Key 绝不进代码/日志/测试。
3. 每个检查点（§9 K1-K7）跑测试全绿再进下一段。除 §4-T10 征得同意的回滚点外，不 git commit。
4. 用户是非工程师个人用户：所有失败路径「自动兜底 + 前端日志标红」，绝不中断出书；删除性/花钱性动作前询问。
5. 质检回路原则（本版核心）：LLM 结构输出不轻信，过确定性质检门才用；不过门带反馈自动重试最多 2 次；重试用尽 → 兜底出书 + 前端日志标「需人工复核」。不阻断、不死循环、坏结果不藏。

## 1. 背景

生成管线（MD/EPUB）核心是结构启发式规则堆。实测规模：text_utils 16 个结构函数 + epub 8 个切章函数合计 ~811 行（不含 ~230 行 CSS，无灌水），其中 is_toc_page 实为 6 条 return-True 判据（非 7）。是几十本书逐本踩坑攒的补丁，不可持续。 数据库实测（output/batch_ocr.db，45,506 页）：108 本有内容书 / 93 本 done（原计划「70 本」是旧快照偏低，已校准）；GLM 28,352 页 0 错 0 空；含 ## 标题页占「有 md 内容页」的 28.8%（占总页 18.1%，结构信息不足）；834 页 pending（中断书主体）；28 页全链空实为漏判空白页；fallback 链（GLM→Paddle→Rapid）健康。

已锁决策：① 旧规则堆彻底删；② 只出纯净版一份；③ 字数守恒 ≥95%；④ 结构恢复 = 自定义多层 LLM cascade（OpenAI-compatible）；⑤ vlm-ocr 云端视觉卡片本轮做；⑥ 质量信息走前端日志（不单独报告文件）；⑦ 识别链路不重写只补漏；⑧ 交互模式默认关——全自动跑完，失败标红进日志，不打断；⑨ 新增：确定性质检门 + 自动重试回路 + 硬交付线。

## 2. 现状地图（已校准）

| 位置 | 处置 |
|---|---|
| `main.py:626 run_output` / `:199 run_recognize` / `:994 _create_ocr_router` | 改（接 v2 / blank 终判 / 加 vlm 档） |
| `core/ocr_router.py`(:105 get_recommended_dpi)、`glm_ocr_adapter.py`(:50 GLMOCREngine)、`database.py`(:31 _exec/:126 _migrate_tables) | 不动（新引擎透明接入） |
| `core/output_manager.py`（仅 90 行薄编排层，`_collect_page_blocks`:24） | 改：删除其对 `structure_document_markdown` 的调用（:88），改走 v2 pipeline；`_collect_page_blocks` 保留 |
| `core/epub_generator.py` | 结构段 ~331-666 删（原计划 355-703 两头不准：起点漏 331-353 常量段、终点误包保留函数 `_extract_sections`:667）；渲染打包段保留 |
| `core/text_utils.py` | 结构规则删（见 T10）；R1-R8 清洗/跨页合并/排版函数保留 |
| `gui.py`（3343 行） | 按 §4-T9 改（子进程 + `[STATUS]` 行协议 + 失败/降级/标红日志呈现） |
| `model_cards.json` | 只需新增 struct_cards（visual_cards:5 已存在，不必新增） |
| `config.yaml` | ocr.engines 加 vlm 档 |

保留资产：`clean_publish_markdown`(R1-R8)、`_merge_cross_page_paragraphs`、`inject_heading_anchors_and_toc`、`heading_slug`、`_normalize_title`、`classify_heading`、`_MD_HEADING_RE`、`_PAGE_NOISE_RE`、`_looks_like_body_sentence`、`words_to_markdown`/`_detect_columns`；epub 侧 `_chapter_to_xhtml`、`_build_opf`、`_build_nav`、`_extract_sections`、`_degrade_to_safe`、`_postprocess_footnotes_xhtml`、`_wrap_poetry`、`_annotate_semantic_blocks`、`_CSS`、打包、`epub_validator`。 删除前必修：`text_utils:618 structure_document_markdown` 当前被 `output_manager:88` 调用，删前须同步改该调用点，否则 MD 链断。

## 3. 目标架构（六阶段 + outline 缓存 + 质检回路）

```
db 页记录
 → ① collect      _collect_page_blocks（沿用）+ 完整性预检（pending/error 计数）
 → ② page_polish  逐页选优（ocr_md_text > words重排 > ocr_text）；算全书内容 hash（缓存 key）；非空不变量
 → ③ evidence     前40页宽松捞候选（宁滥勿缺，LLM 甄别）
 → ④ llm_structure 先查 outline 缓存（output/structure_cache/{hash}.json）；
                   miss → 多层 cascade → 严格 JSON → 【确定性质检门】（含 no_chapters 合法性核查）
                   → 不过门带反馈重试≤2 → 仍不过 → 降级（GLM标题/整本一章）+ 标「需复核」
                   → 过门 → 结果+统计写缓存
 → ⑤ assemble     锚点切章（校验与切章共用同一匹配函数）+ 字数守恒 ≥95%（修正口径）
 → ⑥ clean_render clean_publish_markdown 唯一出出口 → MD(TOC) + EPUB3 → epubcheck 0错0警
                   → 【硬交付线】三绿=成品；不达标标「需复核」
```

兜底链（永远出书、永远有字）：

- LLM 判「无章节」→ 经质检门 no_chapters 合法性核查通过 → outline=[] 合法；核查不通过（有目录页证据却判无章节）→ 强制重试。
- LLM 全层失败/质检门重试用尽 → GLM 引擎书保留原始 `##` 标题切章；否则整本一章；标「需人工复核」。
- 识别未完成页 → 「⚠️ 识别失败（页 N）」引用块 + 日志标红 + 事前汇总弹窗。

## 4. 任务分解

### T1 `core/generation/providers.py` — 通用多层 LLM cascade

```python
@dataclass
class LLMLayer:
    base_url: str; api_key: str; model: str
    temperature: float = 0.0; max_tokens: int = 4096
    timeout: tuple = (10, 120); qpm: int = 30; max_concurrent: int = 2

class LLMCascade:
    def chat_json(self, system, user, *, max_retries=1, retry_feedback: str | None = None) -> dict
    def take_usage(self) -> list[dict]
```

- 逐层尝试；单层内网络/限流错误指数退避重试 `max_retries` 次；JSON 解析失败不重试网络，带 `retry_feedback` 可重问一次；全败返回 `{"error_type": ...}` 不抛。
- HTTP：仿 `glm_ocr_adapter._build_retry_session`；错误分类提公共函数（与 `_classify_error` 统一，单点定义）。
- 配置：`model_cards.json → struct_cards.layers`，env 兜底 `STRUCT_LLM_*`。
- 验收：层间降级 / 网络重试 / JSON 围栏剥离 / 反馈重问 / 全失败 error_type / usage 记账。

### T2 `core/generation/llm_structure.py` — 结构恢复 + 质检门 + 重试回路（本版核心增补）

**System 提示词**（措辞可微调，约束不得变）：你是专业的书籍结构分析引擎。分析一本中文书 OCR 后的前部页面，恢复权威章节大纲。规则：只依据给出的材料判断，绝不臆造书中不存在的章节；outline 条目标题必须能在正文里逐字或近似找到（OCR 可能有少量错字）；level 含义 1=部件(卷/篇) 2=章 3=节，不确定用 2；page_hint 是该标题可能出现的页码（1-based），不确定填 null；如果这本书没有明确章节结构（如小说、散文、书信集），outline 返回空数组 []，这是完全合法的答案，不要硬凑；输出严格 JSON，不加解释、不用 markdown 围栏。

**User 模板**：书名《{book_title}》；下面是前 40 页 OCR 材料，格式：【候选标题行】页码 | 行内容（已粗筛，含误报需甄别）；【目录页原文】第 N 页起内容（可能是印刷目录，条目顺序=章顺序，页码在条目尾部）；【正文开头】若干正文页首段（排除误报）。材料：{evidence}。输出 JSON：`{"book_title":"…","toc_pages":[…],"front_matter_end_hint":页码或null,"back_matter_start_hint":页码或null,"outline":[{"title":"…","level":1|2|3,"page_hint":页码或null}]}`。注意：目录条目尾部印刷页码不写进 title；outline 按出现顺序；无章节结构 outline 为空数组。

**确定性质检门（代码裁决，不信任 LLM）—— `quality_gate(outline, evidence, pages) -> (ok, feedback, mode)`**：

- **no_chapters 合法性核查（堵原计划漏洞）**：outline==[] 时，检查 evidence 是否含目录页证据（宽松版 is_toc_page 命中，或【目录页原文】段非空，或候选行含 ≥3 个结构词「第X章/节/篇/卷」）。有证据却判无章节 → 判定矛盾，不合格，feedback="证据含目录页/结构词但判定无章节，请重新分析"。无证据 + 候选行稀疏 → 合法 no_chapters。
- **命中率**：outline 非空时，每条 title 经 `_normalize_title` 后须命中实际页面行（norm 相等，或一侧含另一侧且短者 ≥4 字）；命中率 <60% → 不合格，feedback 列丢弃标题。未命中条目丢弃并计数。
- **单调性**：章（level≤2）page_hint 须单调不减，违者丢弃。
- **Sanity**：章数 ∈ [1,120]，总条目 ≤300；超限判该层不合格。
- **重试回路**：不合格 → 带 feedback 让同一 cascade 重出，最多 2 次；2 次仍不合格 → 降级（有 GLM 页 level≤2 标题 → glm_headings；否则 single_chapter）+ 报告记 degradation + 标「需人工复核」。合格 → 进 ⑤。
- 匹配器 `match_title_in_pages(title, pages)` 导出，⑤ 复用同一函数（校验命中 = 切章命中）。

### T3 `core/generation/evidence.py` — 证据收集

三段材料：① 前 40 页「短行(≤30字)/MD标题行/含 第X章·节·篇·卷 结构词」候选行，格式 `页码 | 行`；② 宽松版目录页原文（只保留点引线≥2、目录头两种强特征，旧 6 判据其余全删）每页截 3000 字；③ 前 3 个正文页首段各 500 字。总量：候选行 ≤400 条，整段 ≤24k 字符。

### T4 `core/generation/polish.py` — 逐页规整 + outline 缓存

复用 `_collect_page_blocks` 输出 + 每页字符数（守恒基数）+ GLM 页标题行抽取（兜底用）。缓存 key（C2）：`sha256(file_path + "\n" + 每页 (page_num, content_hash) 序列)`——re-OCR 后自动失效，纯重输出命中。缓存文件 `output/structure_cache/{key}.json`：`{book, content_hash, outline, llm_stats, structure_mode, created_at}`；命中跳过 ③④ 的 LLM 调用，记 `cache_hit: true`。

### T5 `core/generation/assemble.py` — 切章与守恒 + 硬交付线（本版核心增补）

切章：有 outline → 章条目经 `match_title_in_pages` 找首个命中行作锚点，按页序切章；两行拆分标题（「第一章」+「绪论」）拼接再匹配；未命中条目内容归前章，不造占位章；首锚点前 → 前言章；`back_matter_start_hint`/保留的 `_is_back_matter` 命中点起 → 附录章。无 outline（含 LLM 判无章节且质检门过）→ GLM 页 level≤2 标题切章（norm 去重）；再无 → 整本一章。跨页合并 `_merge_cross_page_paragraphs` 在切章前全页跑。

字数守恒（修正口径 C1）：分母 = Σ 非错误、非空白、**非目录页**（宽松版 ∪ LLM toc_pages）、非图表占位页 的 content 字符数；分子 = Σ 各章 md 字符数。<95% → 先把「被跳过的页」追加进相邻章重算 → 仍 <95% → 尾章收编剩余 → 仍 <95% 标「需复核」但照常出书。章 dict：`{title, md, level, front_matter}`。

**硬交付线**（assemble 后判 mode，render 后判 epubcheck/守恒）—— `delivery_verdict(report) -> "pass"|"review"`：

- 三绿 = pass（成品）：① epubcheck 0错0警；② 守恒 ≥95%；③ structure_mode 有依据：llm（质检门过）/ no_chapters（合法性核查过）/ glm_headings（降级但有 GLM 标题）/ single_chapter（仅当真无任何结构且无 GLM 标题）。
- 任一不达标 = review（需人工复核）：含「LLM 全失败兜底成 single_chapter」「守恒<95% 重算后仍不达标」「epubcheck 有错警」。
- `report.quality = {overall, gates:{epubcheck, conservation, structure}}`。

### T6 `core/generation/render.py` + `pipeline.py`

`pipeline.py::generate(output_dir, filename, pages, options, progress_cb) -> {md, epub, report}` 为唯一入口。render：每章 `clean_publish_markdown` 一次（幂等）→ MD（章标题转 `#`/`##` + `inject_heading_anchors_and_toc`）→ EPUB（保留渲染段抽成 `pack_epub(...)`）→ epubcheck。

报告数据契约（report dict，默认不落盘，前端日志呈现；回归脚本从返回值取，CLI `--save-report` 可选落盘）：

```json
{"file","generated_at","pipeline":"v2","structure_mode","cache_hit":false,
 "quality":{"overall":"pass|review","gates":{"epubcheck":bool,"conservation":bool,"structure":bool}},
 "stages":{"collect":{"ms":0,"pages":0},"polish":{"ms":0},"evidence":{"ms":0,"candidate_lines":0,"toc_pages":[]},"llm":{"ms":0},"assemble":{"ms":0},"render":{"ms":0}},
 "llm_calls":[{"layer","model","attempt","ok","returned","matched","dropped","retry_feedback","error_type"}],
 "outline_final":[{"title","level","anchor_page"}],
 "degradation": null,
 "chapters":[{"title","start_page","chars"}],
 "conservation":{"denominator":0,"numerator":0,"ratio":0.0,"ok":true,"excluded":{"toc_pages":0,"blank":0,"error":0,"chart":0}},
 "recognition":{"pending_pages":0,"error_pages":0},
 "epubcheck":{"pass":true,"message":""}}
```

（原计划 reports/{书名}.json 落盘 + F5 独立报告查看器 → 取消，按用户反馈走前端日志。）

### T7 `core/vlm_ocr_adapter.py` — 云端视觉 OCR

接口对齐 GLMOCREngine（`ocr_image`/`available`/`take_usage`/错误分类/`core/rate_limiter.py` 限流）。图片：长边 ≤2000px、JPEG q85、base64 → OpenAI-compatible chat.completions（temperature:0, max_tokens:8192, detail:"high"）。内置 OCR 提示词（卡片 extra.prompt 可覆盖）：你是专业的书籍 OCR 引擎。输入是书籍内页图片。把页面上所有文字完整提取为 Markdown：按视觉字号判断标题层级用 #/##/### 标注；正文段落原样保留；不总结不翻译不改写不加解释；表格输出 Markdown 表格；图片/公式位置用 [图][公式] 占位；忽略页眉页脚页码；只输出 Markdown 本身。返回 md 走 `_clean_ocr_markdown`（从 glm adapter 提为公共函数共用）。`ocr_router.get_recommended_dpi` 加档 vlm→150；`_create_ocr_router` 加 `engine_map["vlm-ocr"]`，fallback 顺序 `["vlm-ocr","glm-ocr","paddleocr","rapid-ocr"]`。

### T8 识别链路补漏（main.py）

重试穷尽且无 text_fallback：放宽阈值 0.98 复判 `_is_blank_page`，是 → done + engine="blank_inferred"；写一次性修复函数按同规则改写历史 empty_ocr_text error 页。`run_output` 预检 stats 加 `{"pending_pages":N,"error_pages":N}`，CLI 打 WARNING。

### T9 前端工作包（gui.py = 子进程跑 main.py + [STATUS] 行协议 + 失败/降级/标红日志呈现）

- **F1 事件协议**：新增 `[EVENT] {json}` 行：`llm_degraded`（层失败明细+所用兜底）/ `recognition_incomplete`（file/pending/error）/ `book_done`（quality.overall/守恒率/structure_mode/需复核原因）。`--interactive`（默认关）时子进程遇 LLM 全败打 `llm_confirm_wait` 轮询信号文件；默认全自动兜底不打断。
- **F2 卡片编辑器 + 测试 + env 同步**：`_edit_card_dialog` 支持 subtype:"vlm" extra 字段组（prompt/temperature/max_tokens/qpm/max_concurrent/detail/max_image_edge/jpeg_quality），空值=内置默认。`_do_test_connection` 按 subtype 分流：vlm → `_test_vlm_card`（chat.completions + PIL 绘 64×128 含「测」字测试图，断言返回含该字；修 `_test_visual_card` 硬编码 layout_parsing 之坏）；struct 层 → ping。`_sync_env_file` 增写 VLM_API_KEY/VLM_BASE_URL/VLM_MODEL 及 struct 层键。选 vlm 卡显示成本预估（每页 1 次视觉调用，db 已知页数文件显示「约 N 页 ≈ N 次调用」）。
- **F3 结构恢复层编辑器**：模型配置页新「结构恢复」区：有序层列表（base_url/api_key/model + 上移下移/启用勾选）+「测试本层」+「整体测试」；存 `struct_cards.layers`。未配层时输出前提示「结构恢复未配置，章节将依赖引擎标题或整本一章」→「继续」/「去配置」。空态文案「未配置则跳过 LLM 结构恢复，仍会出书」。
- **F4 进度与状态 + 失败呈现**（用户强调的设计点）：`_parse_status` 渲染六阶段名；LLM 阶段显示「结构分析：第N层…重试…」；quality.overall=="review" 或 pending>0 的书日志行标红。书完成 → 摘要行（章数/守恒率/模式/quality.overall/需复核原因）。批次结束汇总：「结构恢复共 N 次调用 / 命中缓存 M 本 / 降级 K 本 / 绿灯 X 本可交付 / 需复核 Y 本」。LLM 失败信息正确呈现：error_type 映射人话（missing_api_key→「未配置 API Key」/rate_limited→「限流，已自动退避」/network_error→「网络不通」/quota_error→「额度不足」/sensitive_content→「内容被安全策略拦截」），日志分类着色。连接失败弹窗：测试本层/vlm 卡失败 → 弹窗显示分类+原因+「去配置」按钮，不静默。进程内「从缓存重输出」接 progress_cb（C8）。
- **F5（简化）**：完成弹窗显示摘要 + 标红/绿灯区分 + 需复核原因；不单独做报告查看器 Toplevel（信息已在日志和摘要）；CLI --save-report 落盘时「打开 JSON」可选，否则置灰。
- **F6 识别未完成汇总弹窗**（一次弹全批）：输出前进程内只读查 db：pending/error 书列表 + 耗时预估（约 N 页 × 每页 M 秒[glm≈2s/paddle≈3s/rapid≈1s/vlm≈4s] ≈ X 分钟）→「续跑识别」/「照常输出」/「取消」。
- **F7 走查清单**（并入 K5）：首启零配置 / 只有 GLM key / vlm 无 key / struct 空层 / 断网中途取消 / 缺 markdown 库（epub 禁用不崩）/ 旧 v1 书重输出 / 中文路径含空格 / 旧 model_cards.json 无 struct_cards、vlm 字段不崩（C10）/ vlm 卡测试按钮 / outline 缓存命中第二次零 LLM / 质检门触发重试 / 重试用尽标「需复核」日志可见 / no_chapters 合法书不误标红。
- **F8 状态覆盖矩阵**（逐格验证）：首启零配置(无引擎/无层/启动前拦截引导)｜只有 GLM key(GLM→Paddle→Rapid/无层→GLM标题兜底/F3提示)｜vlm key 失效(401/429→本地链/测试红+日志分类)｜struct 全挂(降级+事件/报告记 degradation/标红)｜识别中断书(pending N 页/⚠块/F6 汇总)｜无章节小说(no_chapters/报告明示模式/不误标红)｜旧 v1 书重输出(db 有/v2 重算缓存/可重输出)。

### T10 切换与删除

`run_output` 改调 `pipeline.generate`；`save_markdown_output`/`save_epub_output` 保留签名内部走 v2（GUI 重输出零改动）；`EpubOptions` 加 `structure: str = "llm"`（"none" 跳④）。先同步改 `output_manager:88` 对 `structure_document_markdown` 的调用点。 回滚点（C5）：删除前征得用户同意 → commit 当前状态 + tag `v2-before-cleanup`。回归达标（§8）后删：`text_utils.py` 的 `parse_toc_entries`/`extract_outline_from_pages`/`is_toc_page`/`_is_toc_listing_line`/`apply_outline_promotion`/`_match_outline_title`/`_clean_toc_title`/`sanitize_markdown_headings`/`_promote_structural_lines`/`structure_document_markdown` 及私有 RE；`epub_generator.py` 的 `_clean_pages_for_chaptering`/`_split_chapters`/`_filter_authoritative_outline`/`_CHAPTER_SEQ_RE`/`_GUJI_PIAN_RE`/`_cn_to_int`（范围约 331-666）。删前 grep 确认无残余引用，对应测试同步删/改。

## 5. 配置变更

`model_cards.json`：只需新增 struct_cards（visual_cards 已存在）：

```json
{"struct_cards": {"layers": [
   {"base_url": "https://open.opencode.ai/api/v1", "api_key": "", "model": "", "enabled": true},
   {"base_url": "https://ark.cn-beijing.volces.com/api/v3", "api_key": "", "model": "doubao-…", "enabled": true}]}}
```

visual_cards 已有的 vlm 卡补 `subtype:"vlm"` + extra 字段（prompt/temperature/max_tokens/qpm/max_concurrent/detail/max_image_edge/jpeg_quality）。`config.yaml`：`ocr.engines.vlm: {enabled: true}`（无 key 构造跳过）。`.env`：`VLM_API_KEY/VLM_BASE_URL/VLM_MODEL`、`STRUCT_LLM_*`。向后兼容：缺字段不崩（C10）。

## 6. 数据契约（不许漂移）

- **page_block**：`{page_num, content, is_error, engine, char_count}`。
- **outline 条目**：`{title, level(1|2|3), page_hint}`；校验后加 `anchor_page`。
- **chapter**：`{title, md, level, front_matter}` + `_extract_sections` 注入 `sections`。
- **outline 缓存**：`{book, content_hash, outline, llm_stats, structure_mode, created_at}`。
- **report**：见 T6 schema，只增不改。
- **质检门输出**：`(ok:bool, feedback:str|None, mode:str)`。

## 7. 单元测试（tests/generation/）

| 文件 | 用例 |
|---|---|
| `test_providers.py` | 层间降级/网络退避/围栏剥离/反馈重问/全失败/usage |
| `test_llm_structure.py` | 提示词含书名材料 / 无章节合法路径不重试(C3) / 有目录页证据却判无章节→强制重试(堵洞) / 命中率反馈重问 / 单调丢弃 / 不造占位章 |
| `test_quality_gate.py`（新增） | no_chapters 合法/矛盾 / 命中率阈值 / 单调性 / Sanity 超限 / 重试≤2 用尽降级 |
| `test_evidence.py` | 候选截断/宽松目录判定/≤24k |
| `test_assemble.py` | 锚点切章/两行拼接/未命中归前章/前言附录/守恒分母排除目录页(C1)/尾章收编/GLM标题兜底/整本一章 / 硬交付线 pass/review 判定 |
| `test_cache.py` | 命中零调用/内容变更失效/损坏容错 |
| `test_render_report.py` | MD TOC/report schema/quality 字段/clean 幂等 |
| `test_vlm_adapter.py`（mock） | 图片编码缩放/提示词注入/429/敏感分类/md 清洗 |
| 既有 `tests/` | 全绿（按 T10 同步更新） |

## 8. 回归验收（硬门槛，`scripts/regress_v2.py`）

扫 db 108 本有内容书（原 70 已校准）→ `output/regression/`：

| 指标 | 通过线 |
|---|---|
| epubcheck 0错0警 | ≥ 106/108 |
| 章结构可用（章数 3-80，或 structure_mode=no_chapters/single_chapter 且质检门过） | ≥ 104/108（其余物理极限书，标 review） |
| 字数守恒 ≥95% | ≥ 106/108 |
| 硬交付线 quality.overall==pass | ≥ 100/108（review 本须附明确原因） |
| 温病学/福柯/金匮人工抽查 | 章名对/正文归位/无空章/脚注诗歌不回退 |
| 无 LLM 层基线（C4） | GLM 书→GLM标题兜底；其余整本一章(标 review)；守恒与 epubcheck 仍达标 |
| 缓存确定性（C2） | 同书重跑：章结构逐字节一致，第二次 LLM 调用数=0 |
| no_chapters 防漏 | 有目录页的书不会被误判无章节（抽 5 本目录书验证 outline 非空） |

任一不达标 → 修到达标才许 T10 删除段。

## 9. 执行顺序与检查点

```
T1 ─► K1：test_providers 绿
T2+T3+T4 ─► K2：结构单测+质检门单测绿 + 福柯（无目录书）手工跑通④ + no_chapters 防漏验证
T5+T6 ─► K3：温病/福柯/金匮 v2 出 md+epub，epubcheck 0/0，硬交付线 pass，人工抽查过
T7 ─► K4：mock 单测绿 +（如有 key）真实冒烟 1 页
T8+F1..F7 ─► K5：F7 走查清单全过 + 协议解析单测绿 + 失败信息人话呈现验证
回归 §8 ─► K6：全指标达线
T10 ─► K7：征得同意 commit+tag → 删旧代码 → 全量 pytest 绿 + CLI 端到端（--input ./pdfs --output ./output --formats md,epub）→ CONTEXT.md 同步（≤300行）
```

## 10. 风险与回滚 / 范围外

- LLM 误报：命中实际行是硬闸；最坏退化=章切错字不丢。
- 免费层不稳：多层+退避+全败兜底（降级标 review 不假装成品）。
- 回滚：`v2-before-cleanup` tag；T10 前新旧管线并存（`run_output` 一处开关）。
- 质检门误杀：no_chapters 合法性核查可能把真无章节书误判需重试——靠「候选行结构词<3 + 无目录页证据」放宽；重试 2 次后仍按 no_chapters 放行不阻断。
- 范围外（不做）：GUI 整体美化、手动改章名/改大纲编辑器（缓存+温度0保证重跑确定，但不可人工干预——明确不做）、server.py formats 字段、OCR 识别编排重写、独立报告查看器（走前端日志）。

## 执行方式

1. 本计划落盘为 `.zcode/plans/v2-refactor-final.md`。
2. 按 §9 从 T1 开始，每检查点测试全绿再进下一段。
3. T10 删除段前征得用户同意 commit+tag。
4. 归档时同步 CONTEXT.md（≤300行）。

## 相对原计划的本版变更摘要（供核对）

1. 数字校准：70本→108本有内容/93本done；规则堆 ~811 行；is_toc_page 6 判据；含##标题 28.8%（有md内容页口径）。
2. 行号校准：epub 结构段删除范围 355-703 → ~331-666；补 output_manager:88 调用点同步处理。
3. 配置校准：只需新增 struct_cards（visual_cards 已存在）。
4. 新增质检门+重试回路（T2）：堵 no_chapters 漏洞；新增 test_quality_gate。
5. 新增硬交付线（T5）：三绿=成品，不达标标 review；report 加 quality 字段。
6. 前端简化（T6/F5）：取消 reports 落盘+独立报告查看器，走前端日志+完成摘要标红/绿灯；error_type 人话映射；连接失败弹窗。
7. 回归验收：分母改 108，加硬交付线 + no_chapters 防漏项。

## 执行增补（2026-08-16 审查后确认，执行时落实）

1. **锚点匹配排除目录页**（审查发现的关键隐患）：大纲条目源自目录页，章名必然最先命中目录页行——`match_title_in_pages` 的搜索页池必须排除目录页（LLM `toc_pages` ∪ 宽松判定命中页），否则全部章锚到目录页、整本切坏且守恒仍达标。校验与切章共用该匹配器，同步生效。
2. **db 引擎字符串口径**：db 存 `glm`/`paddleocr`/`rapid`（非卡片 id `glm-ocr` 等）；T8 历史修复函数与 page_polish 引擎判断按 db 值写。历史遗留 36 页 mineru / 23 页 paddleocr-vl 由选优逻辑天然覆盖，不特判。
3. **Key 处置**：真实 GLM Key 已从工作区 model_cards.json 移除（未提交），但 git 历史仍有——需用户在平台作废重发；代码侧保证任何日志/报告/测试不输出 Key。

## 执行期发现与修复（2026-08-17 实跑记录，供回归对照）

1. **切片语义**（K3 温病守恒 67% 根因）：下一章锚点在页中间时，该页锚点前的半页内容原被静默丢弃——`_slice_md` 改为「end 锚点页的 [0,end_li) 行归前一章」；锚点在行 0 时整页属下一章。
2. **两行拼接过度匹配**：任意上文行 + 章标题行拼接会产生假锚点——拼接仅当首行本身是标题的短前缀（如「第一章」）。
3. **目录续页**（K3 温病锚点全错根因）：GLM 把印刷目录渲染成 md 标题/短行混合，宽松判定和 LLM toc_pages 各漏几页——补「目录条目行（短内容+尾页码）≥6 且无长句」第三强特征 + **连续块补齐**（已确认目录页之间 ≤2 页空隙整段补上，仅前 40 页内）。
4. **back_matter hint 位置合法性**（K3 温病全书并成附录章根因）：LLM 曾把目录区报成附录起点——hint 必须 ≥60% 页位才可信，否则回落首行内容检测。
5. **R9 伪链接清洗**：OCR 引注「[注](p.159)」渲染成非法 URL（epubcheck RSC-020/007）——非法/死目标去链接语法留文字；R4 扩到表格族标签（`<caption>` 错位）。
6. **章级 outline**：glm-4-flash 对含节级的大 outline 会截断/500——提示词改为只要卷/章两级（≤60 条）；assemble 只按 level≤2 切章（节留章内），双保险消除碎片章。
7. **推理模型关思考**：OpenCode Zen 的 deepseek-v4-flash-free 不关思考会把全部 token 烧在 reasoning_content、正文恒空——LLMLayer 加 `reasoning_effort` 字段（"none"）。
8. **结构层 Key 只进 .env**：load_struct_layers 支持「卡片留空字段从 STRUCT_LLM_* env 补齐」——Key 永不进 git 跟踪的 model_cards.json；独立脚本必须 `load_env()`（回归脚本踩过：不加载 → 全部降级）。
9. **epub 路径**：pack_epub 输出必须 resolve 成绝对路径（validate_epub 以 jar 目录为 cwd，相对路径 File not found）。
10. **清洗唯一出口**：MD/EPUB 共用——pipeline 在 render 前对每章 clean 一次（圈号脚注等清洗对 EPUB 同样生效）。
