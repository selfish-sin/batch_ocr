# batch_ocr CONTEXT

> 最近核对：2026-08-17（v2 重构完成：六阶段管线 + LLM 结构恢复 + 质检门 + 硬交付线；K6 回归全绿，T10 旧规则堆已删）

## 一分钟速览

批量 PDF/图片 OCR → Markdown / EPUB。正式流程：`recognize` + `output`。

```text
输入 -> scanner -> Database
              -> OCREngineRouter（vlm/GLM 云端 → Paddle 本地 → Rapid 兜底）
              -> run_output → core/generation/pipeline（六阶段）
              -> output/{markdown,epub}/{name}.{md,epub}
```

## 引擎档位（v2 现状）

| 档位 | 引擎 | 默认 | 说明 |
|---|---|---|---|
| 高 | vlm-ocr / GLM-OCR | 可选 | 云端，需 API Key；vlm 卡片带视觉提示词，长边≤2000px JPEG q85 |
| **中** | **PaddleOCR 经典** | **是** | 常驻 worker；非 VL；输出 MD |
| 低 | RapidOCR | 兜底 | 进程内 ONNX，快 |
| 退役 | MinerU / PaddleOCR-VL | — | 已移除整套适配器/卡片/进程管理（含测试） |

Fallback：`vlm-ocr → glm-ocr → paddleocr → rapid-ocr`（vlm 无 key 自动跳过）。

## v2 生成管线（core/generation/，T1-T6）

`pipeline.generate(output_dir, filename, pages, GenerateOptions, progress_cb) -> {md, epub, report}` 是唯一入口（main.py `run_output` / `save_markdown_output` / `save_epub_output` / `save_epub_from_text|file` 全部走它）。

```
db 页记录
 → ① collect     _collect_page_blocks（沿用）+ 完整性预检（pending/error 计数）
 → ② page_polish 逐页选优（ocr_md_text > words重排 > ocr_text）+ 内容 hash（缓存 key）
 → ③ evidence    前40页宽松捞候选（宁滥勿缺，LLM 甄别）
 → ④ llm_structure 查缓存 output/structure_cache/{hash}.json → miss 则多层 LLM cascade
                   → 严格 JSON → 【确定性质检门】→ 不过门带反馈重试 ≤2 → 仍不过降级
 → ⑤ assemble    锚点切章（校验与切章共用 match_title_in_pages）+ 字数守恒 ≥95%
 → ⑥ render      clean_publish_markdown 唯一出出口 → MD(TOC) + EPUB3 → epubcheck 0错0警
                  → 【硬交付线】三绿=pass 成品；不达标标「需复核」
```

- **结构模式**（report.structure_mode）：`llm`（质检门过）/ `no_chapters`（合法性核查过）/ `glm_headings`（降级，GLM ## 标题切）/ `single_chapter`（无任何结构，标「需复核」）。
- **兜底链（永远出书）**：LLM 全败 → GLM 页标题切章 → 整本一章；识别未完成页 → 「⚠️ 识别失败（页 N）」引用块 + 事件 `recognition_incomplete`。
- **缓存**：outline 缓存 key = `sha256(file_path + 每页(page_num, content_hash))`——re-OCR 后自动失效，纯重输出命中（二次零 LLM 调用，C2 有回归锁）。
- **report dict** 不默认落盘，质量信息走前端日志（GUI `[EVENT]` 协议 + 标红）；CLI `--save-report` 可选落盘。

### 确定性质检门（core/generation/llm_structure.py quality_gate）

- no_chapters 合法性核查：LLM 判无章节但证据含目录页/结构词≥3 → 判定矛盾，强制重试（堵漏洞）。
- 命中率：outline 每条 title 须 norm 命中实际页行（排除目录页）；<60% 不合格，带反馈重问。
- 单调性：level≤2 page_hint 须单调不减；Sanity：章数 ∈[1,120]，总条目 ≤300。
- 重试 ≤2 仍不过 → 降级 + 报告记 degradation + 标「需人工复核」。

### 切章与守恒（core/generation/assemble.py）

- 锚点切章：章条目经 `match_title_in_pages`（与校验共用）找首个命中行；两行拆分标题（「第一章」+「绪论」）拼接再匹配；未命中条目内容归前章，**不造占位章**；首锚点前 → 前言章；`back_matter_start_hint` 须 ≥60% 页位才可信 + `_is_back_matter`（epub_generator 保留）命中点起 → 附录章。
- 切片语义：下一章锚点页的 [0,锚点行) 归前一章（锚点在行 0 时整页属下一章）。
- 守恒口径：分母 = 非错误、非空白、非目录页（宽松 ∪ LLM toc_pages）、非图表占位页的字符数；<95% 先把被跳过页追加进相邻章重算 → 仍不足尾章收编 → 仍 <95% 标「需复核」但照常出书。
- 无 outline：GLM 页 level≤2 标题切章（norm 去重）；再无 → 整本一章。

## 关键文件

| 文件 | 作用（何时读） |
|---|---|
| `core/generation/pipeline.py` | 六阶段编排 + GenerateOptions + 报告契约（改输出流程时读） |
| `core/generation/providers.py` | LLMLayer/LLMCascade 多层 LLM 级联 + load_struct_layers（配结构层/层降级逻辑） |
| `core/generation/llm_structure.py` | recover_structure + quality_gate + match_title_in_pages（结构恢复/质检门） |
| `core/generation/evidence.py` | 前40页证据收集 + is_toc_page_loose（导入自 text_utils） |
| `core/generation/assemble.py` | 锚点切章 + 守恒 + delivery_verdict（硬交付线） |
| `core/generation/polish.py` | 逐页规整 + outline 缓存（compute_cache_key/load/save） |
| `core/generation/render.py` | render_markdown + pack_epub + epubcheck 硬验收 |
| `core/text_utils.py` | words_to_markdown / clean_publish_markdown（R1-R11 唯一清洗出口）/ inject_heading_anchors_and_toc / is_toc_page_loose / _merge_cross_page_paragraphs（旧结构规则已删） |
| `core/output_manager.py` | save_markdown_output + _collect_page_blocks（页面收集不变量） |
| `core/epub_generator.py` | 渲染打包段：_chapter_to_xhtml / _build_opf / _build_nav / _extract_sections / _wrap_poetry / _annotate_semantic_blocks / _CSS / save_epub_output|from_text|from_file（v2 均走 pipeline） |
| `core/epub_validator.py` | validate_epub：epubcheck 0错0警硬验收（ASCII 临时副本校验） |
| `core/vlm_ocr_adapter.py` | 云端视觉 OCR（对齐 GLMOCREngine 接口） |
| `core/ocr_router.py` | 引擎路由/降级 + get_recommended_dpi |
| `scripts/regress_v2.py` | §8 回归验收（108 本口径，K6 门槛） |
| `model_cards.json` | struct_cards（结构层）+ visual_cards（vlm 卡） |
| `config.yaml` | ocr.engines 档位（vlm 已加） |

## 配置

- **结构层**（`model_cards.json → struct_cards.layers`，env 兜底 `STRUCT_LLM_*`）：有序多层 LLM，逐层降级。
  - L1 glm-5.2（SenseNova `https://token.sensenova.cn/v1`）；L2 deepseek-v4-flash（SenseNova，推理模型必须 `reasoning_effort:"none"`，否则 token 全烧在思考里、正文恒空）；L3/L4 OpenCode free 兜底（`api_key_env: OPENCODE_API_KEY` 按层取 Key，Go 端点是 `/zen/go/v1`）。
  - **Key 只存 .env（gitignored），绝不进 git 跟踪文件**。独立脚本必须先 `load_env()`，否则层判空全降级。
  - 未配层 → 降级出书（GLM 标题或整本一章），不假装成品。
- **vlm 卡**：visual_cards 的 subtype:"vlm" 卡片，extra 字段（prompt/temperature/max_tokens/qpm/max_concurrent/detail/max_image_edge/jpeg_quality），空值=内置默认。GUI 卡片编辑器可配，测试按钮用 PIL 绘 64×128「测」字图断言。
- 向后兼容：缺字段不崩（C10 有测试）。

## CLI

```powershell
python main.py --input ./pdfs --output ./output
python main.py --input ./pdfs --output ./output --formats md,epub
python main.py --input ./pdfs --output ./output --ocr-card paddleocr
python main.py --input ./pdfs --output ./output --repair-blank   # 0.98 阈值复判空白页
python gui.py
```

`--formats`：`md`（默认）/ `epub` / `md,epub`。输出：`output/markdown/{name}.md`、`output/epub/{name}.epub`。
`--stages`：`recognize,output`（默认），可只跑 output。`--force` 忽略缓存；`--save-report` 落盘 JSON 报告。

## 坑点表（都有回归用例锁定，改相关代码前先看测试）

| # | 坑 | 对策 |
|---|---|---|
| 1 | 目录页三重排除口径 | 宽松判定（点引线≥2/目录头/「短条目+尾页码」第三特征）∪ LLM toc_pages ∪ 连续块补齐（≤2页空隙，限前40页）；质检门锚点匹配与 assemble 切章**共用同一匹配器**且排除目录页，否则全部章锚到目录页 |
| 2 | R9 伪链接必须在 R10 之后 | LaTeX 解包会把 `[6]$(p.139\backslash 165)$` 拼成 `[6](p.139 165)` 带空格 URL 死链（RSC-020/007）；R9 殿后兜 R10 产物 |
| 3 | `_strip_latex` 幂等 | `\epsilon_{\text{x}}` 嵌套花括号在命令剥壳后才变简单形态，须末尾再展开一次（adapter+输出层两遍清洗结果必须一致） |
| 4 | markdown 扩展禁用 attr_list | OCR/希腊字母残留花括号会被 `extra` 的 attr_list 变成 `<em epołoa="epołoa">` 非法属性（RSC-005）；用显式扩展列表 |
| 5 | epub 文件名/路径 | pack_epub 文件名 >60 字符截断+散列；输出必须 resolve 绝对路径（validate_epub 以 jar 目录为 cwd） |
| 6 | epubcheck 校验 | 一律 ASCII 临时副本校验（免疫中文长文件名） |
| 7 | 推理模型关思考 | OpenCode Zen free 系必须 `reasoning_effort:"none"`；glm-5.2 偶发 429（v4-flash 二层秒接）；OpenCode Go 端点 /zen/go/v1（gpt-5.6-luna 区域封锁不可用） |
| 8 | 切片语义 | 下一章锚点页 [0,锚点行) 归前一章；back_matter hint 必须 ≥60% 页位才可信，内容检测限书后半部 |
| 9 | 两行拼接过度匹配 | 仅当首行本身是标题短前缀（如「第一章」）才与下行拼接 |
| 10 | 单测隔离 | tests/test_epub_generator.py 用 `_NoStructLayers` mixin、tests/generation/test_render_report.py setUp patch——不隔离会打真实 LLM 且污染 output/structure_cache |
| 11 | 结构层 Key | 卡片留空字段从 STRUCT_LLM_* env 补齐；独立脚本先 load_env() |
| 12 | 章数 sanity | 质检门 LLM 大纲章数 ∈[1,120]；glm_headings 锚点来自 OCR 实页无幻觉风险，回归判据按页数放宽（680 页辞典 262 词条真实） |
| 13 | 识别未完成 | blank 0.98 终判 + engine="blank_inferred"；一次性修复函数改写历史 empty_ocr_text 错误页；GUI 批次前弹汇总 |

## 硬交付线（T5）

三绿 = pass：① epubcheck 0错0警 ② 守恒 ≥95% ③ structure_mode 有依据。任一不达标 = review（前端日志标红 + 需复核原因）。回归通过线（108 本）：epubcheck ≥106、结构 ≥104、守恒 ≥106、交付 ≥100。

## 回归（scripts/regress_v2.py）

`python scripts/regress_v2.py`（全量 ~14min；`--sample N` 快速验证；`--skip-baseline`）。输出 `output/regression/{epub,reports,cache,summary.json}`。第 6 轮（2026-08-17）全达线：epubcheck 108/108、结构 104/108、守恒 108/108、交付 107/108、缓存确定性/no_chapters 防漏/无 LLM 基线全绿。4 本结构不可用均为物理极限（章头不在 OCR 文本，质检门拒绝幻觉锚点是正确行为）。

## 数据库约定

SQLite WAL + `threading.Lock()`，所有写操作走 `Database._exec`；改 schema 必须加 `_migrate_tables`。db 引擎字符串存 `glm`/`paddleocr`/`rapid`（非卡片 id）。

## 用户待办（提醒过）

- git 历史残留旧 GLM Key，需在智谱平台作废重发。
- GUI F7 人工走查清单需用户亲手点一遍。
