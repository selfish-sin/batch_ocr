# MD → 精排 EPUB（Pandoc 路线）· Implement

## Unit 1 — MD 契约两处修复（1 commit：5fca1ec）
- [x] `core/text_utils.py::anchor_chapter_sections`：锚点后补空行
- [x] `core/generation/render.py::render_markdown`：章锚点后补空行
- [x] `core/generation/render.py::render_front_matter`：省略空字符串字段（`None`/空串）
- [x] `core/output_identity.py::OUTPUT_RULES_VERSION` 8 → 9
- [x] `docs/md-generation-paradigm.md` 同步（空字段省略、锚点空行）
- [x] `tests/test_publish_clean.py` 更新旧断言 + 新增断言；相关测试全绿
- 验证：`python -m pytest tests/test_publish_clean.py tests/test_output_identity.py tests/generation -q` → 261 passed；全量 1465 passed

## Unit 2 — Pandoc 转换器（1 commit：73d5f34）
- [x] `scripts/epub_style.css`
- [x] `scripts/build_epub.py`（预处理 / metadata / pandoc / page-list / CLI / --check）
- [x] `tests/test_build_epub.py`（18 例：纯函数单测 + Pandoc 集成 + page-list + CLI）
- 实现期新增（设计外，实测逼出来的）：
  - 按 MD 目录深度回写标题层级（消 Pandoc 隐式书名 H1；新体例 28 本里 19 本无 # / 前置 ## 前言）
  - `sanitize_raw_html`：原始 HTML 表/游离 `<tr>` → markdown 表（复用 html_table_to_markdown）、裸 `<br>`→`<br />`
  - `sanitize_links`：伪链接去语法留文字（全量实测 3 本 5 个 RSC-007 死链）
  - `run_epubcheck`：中文路径先复制 ASCII 临时目录（本机 Java 读不了中文路径）
  - page-list nav 的 role 用 `doc-pagelist`（`doc-pagebreak` 对 nav 非法，RSC-005）
- 验证：`python -m pytest tests/test_build_epub.py -q` → 18 passed

## Unit 3 — 样书实跑与 EPUBCheck（产物落 output/books/epub/，gitignored）
- [x] 《萨特的世纪 哲学研究》：EPUBCheck 5.3.0 0 错 0 警；page-list 799；toc 36=36；CJK 守恒 1.000
- [x] 《Marino+ICU+诊疗学（第4版）》：0 错 0 警；page-list 525；表 203/203；图 158/158；CJK 1.001
- [x] 《中医外科学习题集（…“十五”期间）》：0 错 0 警；page-list 315；CJK 1.000
- [x] 全量 28 本新体例 MD 实跑：EPUBCheck 28/28 0 错 0 警
- 已知数据级降级：畸形 LaTeX（如 `\tag{}`、`HCO_3^`）留原文；远程签名图构建时联网抓取

## Unit 4 — 收尾
- [x] CONTEXT.md 同步（当前状态 + 文件索引 + 默认输出格式说明；总 299 行 ≤300）
- [x] `scripts/verify.ps1` → VERIFY OK（1483 passed + 1 skipped + 78 subtests）
- [x] 任务归档（`task.py archive`）
