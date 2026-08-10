# batch_ocr CONTEXT

> 最近核对：2026-08-07 | 以 `main.py`、`server.py`、`model_cards.json` 为准

## 一分钟速览

批量 PDF/图片 OCR → Markdown / EPUB。正式流程：`recognize` + `output`。

```text
输入 -> scanner -> Database
              -> OCREngineRouter
                 高: GLM（云端）
                 中: 经典 PaddleOCR PP-OCRv5 mobile（默认本地）  ← 替换常挂的 MinerU
                 低: RapidOCR 兜底
                 可选: MinerU（config 默认关）
              -> output/{markdown,epub}/{name}.{md,epub}
```

## 引擎档位（2026-07-28）

| 档位 | 引擎 | 默认 | 说明 |
|---|---|---|---|
| 高 | GLM-OCR | 可选 | 云端，需 API Key |
| **中** | **PaddleOCR 经典** | **是** | `D:\path\python.exe` 常驻 worker；**非 VL**；输出 MD |
| 低 | RapidOCR | 兜底 | 进程内 ONNX，快 |
| 可选 | MinerU | 关 | 不稳；卡仍在，`mineru.enabled=false` |
| 退役 | PaddleOCR-VL | — | 太慢；旧槽位自动迁到 `paddleocr` |

Fallback：`GLM → MinerU(若启用) → PaddleOCR → Rapid`

## 关键文件

| 文件 | 作用 |
|---|---|
| `core/paddleocr_adapter.py` | 中层经典 PaddleOCR 适配器 |
| `core/paddleocr_worker.py` | 隔离进程 worker（stdin/stdout JSON 行） |
| `core/ocr_engine.py` | RapidOCR + md_raw |
| `core/text_utils.py` | `words_to_markdown`、`structure_document_markdown`（产出 md body + outline 大纲，epub 复用）；`clean_publish_markdown`（R1-R8 出版清洗，adapter+输出层共用）、`is_toc_page`、`_merge_cross_page_paragraphs`（跨页断句合并） |
| `core/output_manager.py` | `save_markdown_output` + `_collect_page_blocks`（md/epub 共享页面收集，含跨页合并） |
| `core/epub_generator.py` | `save_epub_output`（OCR 页面/db记录或 page_blocks → EPUB3，自动探测输入类型）；`save_epub_from_text`（纯文本块/`list[str]` → EPUB，通用入口）；`save_epub_from_file`（txt/md 文件 → EPUB，自动探测封面）；`EpubOptions`（semantic_blocks/soft_headings/rights 通用化开关）。分章+虚拟锚+nav+跨页合并+圈号脚注 EPUB3 化+诗歌 blockquote+中文 CSS |
| `core/epub_validator.py` | `validate_epub`：调项目内 epubcheck 做 0错误0警告硬验收 |
| `model_cards.json` | `slots.ocr=paddleocr` |
| `config.yaml` | `paddleocr.enabled=true`, `mineru.enabled=false` |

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
  - **虚拟锚**：印刷目录（`extract_outline_from_pages`）有条目但正文匹配不到（OCR 丢字）时，按顺序插虚拟章，nav 标 `class="virtual"` 灰显。**虚拟锚也进 spine**——EPUB3 规范要求 nav 里每个 href 必须指向 spine item（否则 epubcheck 报 RSC-011），虚拟锚占位 xhtml 有提示内容，进 spine 不影响阅读。
  - **圈号脚注 EPUB3 化**：R6 把 `$\textcircled{N}$`（含带空格 `$ \textcircled{N} $`、上标 `$^{\textcircled{N}}$` 三变体）→ `[^N]` 脚注引用；markdown extra 扩展渲染后，`_postprocess_footnotes_xhtml` 把 `<a class="footnote-ref">` 加 `epub:type="noteref"`、`<div class="footnote">` → `<aside epub:type="footnote">`。
  - **诗歌 blockquote**（`_wrap_poetry`）：连续 ≥3 行短句（每行≤20字、无句末标点、非结构行）包成 blockquote，避免每行被 text-indent 缩进。
  - **第X节升 level 3**：`_STRUCT_RULES` 里「第X节」→level 3（h2），「第X章/篇/部/回/卷/集」→level 2（h1）；nav 里 level 3 嵌套到父章 `<ol>` 内（`<li>...<ol>...</ol></li>` 合法结构）。
  - 每章 XHTML 经 `ET.fromstring` 校验，畸形内容降级为转义纯文本，不毁全书。
  - `mimetype` 首位 + `ZIP_STORED` 不压缩；内嵌中文 CSS（含 `.virtual` 灰显、`aside[epub|type="footnote"]` 脚注样式）。
  - **epubcheck 硬验收**（`core/epub_validator.py`）：生成后调 `tools/epubcheck/epubcheck.jar --failonwarnings`，0 错误 0 警告才算通过。jar 不入 git，用 `tools/epubcheck/下载.sh` 重建。validator 用 `encoding="utf-8", errors="replace"` 读 epubcheck 输出（避免 GBK 终端 UnicodeDecodeError）。
  - GUI 缺 `markdown` 库时仅禁用 epub（`HAS_EPUB_LIB=False`），md 不受影响。
  - **通用化（任意中文材料）**：`save_epub_from_text(texts, options)` 接受 `list[str]`（每元素=一页/文本块），`save_epub_from_file(path, ...)` 接受 `.txt`/`.md` 文件，**不依赖 OCR 数据库**。`save_epub_output` 现自动探测 `pages`：含 `content` 键即当作已规整 page_blocks，否则走 `_collect_page_blocks`（db 记录）。通用材料默认 `EpubOptions(semantic_blocks=False)` 避免误标方剂/字段块；`soft_headings=True` 可启用「软标题」识别（无「第X章」字眼的居中短行/独占行补充切章）。封面：传 `cover_path` 或同目录放 `cover.*`/`封面.*` 自动探测。
  - **可复制件直通**：`run_recognize` 阶段 `_classify_pdf_pages` 已判 text_pdf，`pdf_text` 引擎直接写 `ocr_md_text`（engine="pdf_text"），跳过 OCR；`run_output` 从 db 取干净文本做 EPUB。即「能复制就直接复制成功」已接通，无需改 output 层。
- **双栏检测**（`core/text_utils.py:_detect_columns` + `words_to_markdown`）：OCR 阶段按词框 x 坐标中缝间隙判 1/2 栏，双栏时先左栏后右栏排版，避免左右栏交错。md 和 epub 共享同一份保真的 `ocr_md_text`（单一数据源），adapter 入库前已调 `clean_publish_markdown` 清洗（GLM/MinerU 适配器均接入；Rapid/Paddle 经典暂未接入，靠输出层兜底）。
- **server.py 暂不支持 HTTP 选 epub**：`_run_job` 调 `run_workflow` 不传 formats（默认 md）。HTTP epub 选格式需后续给 `JobCreate` 加 `formats` 字段。
