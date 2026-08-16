# batch_ocr CONTEXT

> 最近核对：2026-08-10（EPUB outline 切章+目录识别放宽+GLM标题兜底，通用性实测 70 本中 69 本有解） | 以 `main.py`、`server.py`、`model_cards.json` 为准

## 一分钟速览

批量 PDF/图片 OCR → Markdown / EPUB。正式流程：`recognize` + `output`。

```text
输入 -> scanner -> Database
              -> OCREngineRouter
                 高: GLM（云端）
                 中: 经典 PaddleOCR PP-OCRv5 mobile（默认本地）
                 低: RapidOCR 兜底
              -> output/{markdown,epub}/{name}.{md,epub}
```

## 引擎档位（2026-08-10）

| 档位 | 引擎 | 默认 | 说明 |
|---|---|---|---|
| 高 | GLM-OCR | 可选 | 云端，需 API Key |
| **中** | **PaddleOCR 经典** | **是** | `D:\path\python.exe` 常驻 worker；**非 VL**；输出 MD |
| 低 | RapidOCR | 兜底 | 进程内 ONNX，快 |
| 退役 | MinerU | — | 2GB 显存约束下 hybrid 不可用、pipeline 不稳，已移除整套适配器/卡片/进程管理 |
| 退役 | PaddleOCR-VL | — | 太慢；旧槽位自动迁到 `paddleocr` |

Fallback：`GLM → PaddleOCR → Rapid`

## 关键文件

| 文件 | 作用 |
|---|---|
| `core/paddleocr_adapter.py` | 中层经典 PaddleOCR 适配器 |
| `core/paddleocr_worker.py` | 隔离进程 worker（stdin/stdout JSON 行） |
| `core/ocr_engine.py` | RapidOCR + md_raw |
| `core/text_utils.py` | `words_to_markdown`、`structure_document_markdown`（产出 md body + outline 大纲，epub 复用）；`clean_publish_markdown`（R1-R8 出版清洗，adapter+输出层共用）、`is_toc_page`（点引线/目录头/结构化目录页/目录续页判定）、`_merge_cross_page_paragraphs`（跨页断句合并，目录页不与下页合并） |
| `core/output_manager.py` | `save_markdown_output` + `_collect_page_blocks`（md/epub 共享页面收集，含跨页合并） |
| `core/epub_generator.py` | `save_epub_output`（OCR 页面/db记录或 page_blocks → EPUB3，自动探测输入类型）；`save_epub_from_text`（纯文本块/`list[str]` → EPUB，通用入口）；`save_epub_from_file`（txt/md 文件 → EPUB，自动探测封面）；`EpubOptions`（semantic_blocks/soft_headings/rights 通用化开关）。**outline 驱动切章**（`_filter_authoritative_outline` 清洗+`_split_chapters` 按权威章切，治碎片）+nav 二级嵌套（`_extract_sections`+`_build_nav`）+跨页合并+圈号脚注 EPUB3 化+诗歌 blockquote+中文 CSS+`_chapter_to_xhtml` h3 锚点+降级章锚点保留 |
| `core/epub_validator.py` | `validate_epub`：调项目内 epubcheck 做 0错误0警告硬验收 |
| `model_cards.json` | `slots.ocr=paddleocr` |
| `config.yaml` | `paddleocr.enabled=true`, `mineru` 已移除 |

> `paddleocr_vl_adapter.py` 源码保留但不接入正式链路。

## CLI

```powershell
python main.py --input ./pdfs --output ./output
python main.py --input ./pdfs --output ./output --formats md,epub
python main.py --input ./pdfs --output ./output --ocr-card paddleocr
python main.py --input ./pdfs --output ./output --ocr-card rapid-ocr
python gui.py
```

`--formats`：`md`（默认）/ `epub` / `md,epub`。输出：`output/markdown/{name}.md`、`output/epub/{name}.epub`。
`--formats` 经 `main()` → `run_workflow(formats=)` → `run_output(formats=)` 透传，按选择调 `save_markdown_output` / `save_epub_output`。

## 注意

- 中层 worker 首次加载模型约数十秒，批量开始前会 `ensure_ready` 预热。
- 本机 paddle 为 CPU 版，中层约数秒/页（优于 VL 分钟级）；Rapid 更快。
- 多 worker 时 Rapid 每线程独立实例；PaddleOCR 共享常驻 worker 故 `requires_single_worker=True`。
- **EPUB 生成**（`core/epub_generator.py`）依赖 `markdown` 库（MD→XHTML）。
  - **纯 EPUB3**：nav.xhtml（必填导航）+ `dcterms:modified` + `<html lang xml:lang>` + `xmlns:epub`；**已去 ncx**（不再保留 EPUB2 向后兼容）。
  - 不喂 `structure_document_markdown` 的 body（含「## 书签」TOC 块和页锚点），而是从 `_collect_page_blocks` 取干净逐页内容，经 `_clean_pages_for_chaptering`（清洗+标题提升+目录页剔除）后按 level≤3 标题切章。
  - **清洗双防线**（单一数据源，幂等）：① adapter 入库前调 `clean_publish_markdown`（堵源头）；② 输出层 `_clean_pages_for_chaptering` 再调一次（兜底，救已存的脏数据）。R1-R8 见 `core/text_utils.py` 函数文档。
  - **跨页断句合并**（`_merge_cross_page_paragraphs`）：上页末段不以句末标点收尾 + 下页首段非结构行 → 单 `\n` 连接；目录页（点引线行）不参与合并。
  - **目录页剔除**：`is_toc_page` 判定必须在 `clean_publish_markdown` 之前（R5 会删点引线，删完判不出）；目录页正文不进切章，只贡献大纲。
  - **虚拟锚已禁用**：印刷目录（`extract_outline_from_pages`）有条目但正文匹配不到（OCR 丢字）时，**不再补占位章**——缺失条目不出现在 nav（避免尾部大量空壳文件）。outline 仅用于 `apply_outline_promotion` 标题提升；nav 与 spine 全部由实际切出的章组成，manifest==spine 一致（RSC-011 合规）。
  - **outline 驱动切章**（核心，治本）：`extract_outline_from_pages` 从印刷目录页得到权威大纲，`_filter_authoritative_outline` 按「章序号回退即截断」清洗脏尾部，`_split_chapters(outline=)` 在 outline 非空时**只按精确命中 outline 章级条目的标题切章**，章名用 outline 完整名（去页码尾巴）。**标题拆两行合并**：OCR 把「第一章 绪论」拆成「第一章」+「绪论」两行时，`_split_chapters` 拼下一行再匹配（`第一章`+`绪论`→`第一章 绪论`）。**必须从 db 原始页面走**（`_collect_page_blocks`）；喂 MD 文件时 outline 恒空，退回正则切章。
  - **目录页判定**（`is_toc_page`，text_utils）：① 点引线行≥3；② 目录头+点引线≥1；③ GLM 结构化目录页（目录头+`第X章/节`标题行≥3）；④ **目录续页**（多页目录后续页，无目录头：整页无长正文句[>60字行==0] 且短条目行≥10）。目录页正文不进切章，只贡献 outline；**正文不插入目录页**（用户明确不要）。
  - **跨页合并目录页保护**：`_merge_cross_page_paragraphs` 整页是 `is_toc_page` 时不与下页合并，防目录页吞正文首章标题。
  - **降级章锚点保留**：`_degrade_to_safe` 降级时 `### ` 节标题仍渲染为 `<h3 id>`，保证 nav 二级链接在畸形章里也有锚点可跳。
  - **nav 二级嵌套目录**（`_build_nav` + `_extract_sections`）：章(一级 `<li>`) > 节(二级嵌套 `<ol>`)，节链接到 `chapter-N.xhtml#slug`。前置章不展开二级。
  - **重复章去重**（`_split_chapters`，抄 MD 管线 `inject_heading_anchors_and_toc` 的 `seen_norms`）：同名 level≤2 标题第二次出现时不切新章，降为正文行——堵住目录页引用 / 学习目标里提到别章名被误提升成重复章。仅按 `_normalize_title` 完全匹配去重；短标题（「第一章」）与完整章名（「第一章 绪论」）norm 不同，仍需误提升上下文排除（未做）。
  - **圈号脚注 EPUB3 化**：R6 把 `$\textcircled{N}$`（含带空格 `$ \textcircled{N} $`、上标 `$^{\textcircled{N}}$` 三变体）→ `[^N]` 脚注引用；markdown extra 扩展渲染后，`_postprocess_footnotes_xhtml` 把 `<a class="footnote-ref">` 加 `epub:type="noteref"`、`<div class="footnote">` → `<aside epub:type="footnote">`。
  - **诗歌 blockquote**（`_wrap_poetry`）：连续 ≥3 行短句（每行≤20字、无句末标点、非结构行）包成 blockquote，避免每行被 text-indent 缩进。
  - **第X节升 level 3**：`_STRUCT_RULES` 里「第X节」→level 3（渲染为 `<h3 id>`，进 nav 二级），「第X章/篇/部/回/卷/集」→level 2（h1，nav 一级）；level 3 标题留在章内不再单独成文件。
  - 每章 XHTML 经 `ET.fromstring` 校验，畸形内容降级为转义纯文本，不毁全书。
  - `mimetype` 首位 + `ZIP_STORED` 不压缩；内嵌中文 CSS（含 `aside[epub|type="footnote"]` 脚注样式）。
  - **epubcheck 硬验收**（`core/epub_validator.py`）：生成后调 `tools/epubcheck/epubcheck.jar --failonwarnings`，0 错误 0 警告才算通过。jar 不入 git，用 `tools/epubcheck/下载.sh` 重建。validator 用 `encoding="utf-8", errors="replace"` 读 epubcheck 输出（避免 GBK 终端 UnicodeDecodeError）。
  - GUI 缺 `markdown` 库时仅禁用 epub（`HAS_EPUB_LIB=False`），md 不受影响。
  - **通用化（任意中文材料）**：`save_epub_from_text(texts, options)` 接受 `list[str]`，`save_epub_from_file(path, ...)` 接受 `.txt`/`.md`，**不依赖 OCR 数据库**；`save_epub_output` 自动探测 page_blocks（含 `content` 键）或 db 记录（`ocr_md_text`）。通用材料默认 `EpubOptions(semantic_blocks=False)`；封面：传 `cover_path` 或同目录 `cover.*`/`封面.*` 自动探测。
  - **通用性实测（2026-08-10，db 里 70 本有内容书）**：46 本（66%）目录页识别成功并可提 outline，生成 epub 达温病学效果（实测：温病学/伤寒论/古代城邦/重读马克思/梅洛-庞蒂/伽达默尔/金匮 7 本全成功——章结构对、正文归位、二级锚点全可跳）。
  - **识别放宽**（`is_toc_page`，text_utils）：① 点引线≥3；② 目录头+点引线≥1；③ 目录头+结构行≥3；④ 目录头页短行≥5 长句≤1（梅洛「序 001」连排格式）；⑤ OCR 丢字「## 目」也算目录头；⑥ 无头续页短行≥10 长句==0；⑦ 无头串页排除（短行≥8 但结构词<3 不判，福柯 p8「英语与听力」串页）。**目录页只判前 40 页**（书末索引/丛书书目页整页短条目会误触 toc_like）。
  - **outline 为空时保留 GLM 原始标题**：无目录页/目录 OCR 丢失的书（福柯），`sanitize_markdown_headings` 用 GLM 标过的标题 norm 做 keep_norms 保护，不被打回正文——福柯 29 章成功。
  - **标题清理**（`_normalize_title` + `_clean_toc_title`）：去开头序号（「1. 黑格尔…」）、去点引线页码尾巴（「... ( 1 )」），目录条目与正文标题可对齐（伽达默尔 5 章成功）。
  - **目录层级混乱降级**（`_split_chapters`）：outline L2 >30 判定目录被方剂/小标题污染（金匮 257 条 L2 只 14 条真篇名），只信「篇名/第X章」当章。**古医籍篇名**（`_GUJI_PIAN_RE`「脏腑经络先后病脉证第X」，允许 OCR 丢序号）金匮 12 篇名章。
  - **物理上限（仅剩）**：目录页 OCR 彻底丢失的书（大通胀：全书无「目录」字样，OCR 串页）——规则无解，需重跑 OCR 或 AI。
  - **可复制件直通**：`run_recognize` 阶段 `_classify_pdf_pages` 已判 text_pdf，`pdf_text` 引擎直接写 `ocr_md_text`（engine="pdf_text"），跳过 OCR；`run_output` 从 db 取干净文本做 EPUB。即「能复制就直接复制成功」已接通，无需改 output 层。
  - **双栏检测**（`core/text_utils.py:_detect_columns` + `words_to_markdown`）：OCR 阶段按词框 x 坐标中缝间隙判 1/2 栏，双栏时先左栏后右栏排版，避免左右栏交错。md 和 epub 共享同一份保真的 `ocr_md_text`（单一数据源），adapter 入库前已调 `clean_publish_markdown` 清洗（GLM 适配器已接入；Rapid/Paddle 经典暂未接入，靠输出层兜底）。
- **server.py 暂不支持 HTTP 选 epub**：`_run_job` 调 `run_workflow` 不传 formats（默认 md）。HTTP epub 选格式需后续给 `JobCreate` 加 `formats` 字段。
