# EPUB 触点全量盘点（2026-12-10，两路只读探索汇总）

> 用于删除 EPUB 生成功能的实现依据。所有路径相对仓库根，行号为 2026-12-10 实测。

## 1. 纯 EPUB 可删（整块移除）

| 位置 | 内容 |
|---|---|
| `core/epub_generator.py:48-54` | `_XHTML_NS`、`_IMAGE_MEDIA_TYPES` |
| `core/epub_generator.py:81-320` | `_CSS`（240 行 EPUB 样式表） |
| `core/epub_generator.py:380-549` | `_degrade_to_safe`、`_XhtmlBalancer`、`_salvage_balanced` |
| `core/epub_generator.py:558-723` | `_extract_inline_footnotes`、`_postprocess_footnotes_xhtml`、`_wrap_poetry`、`_annotate_semantic_blocks` |
| `core/epub_generator.py:726-790` | `_postprocess_semantic_xhtml`（p.fld/caption/thead/dt） |
| `core/epub_generator.py:793-1032` | `_MD_EXTENSIONS`、MathML 全链路（`_strip_mathop`/`_repair_mathml_children`/`_math_to_mathml`/`_md_to_xhtml5`）、`_chapter_to_xhtml` |
| `core/epub_generator.py:1048-1245` | `_md_has_math`、`_build_opf`、`_build_nav`、`_CONTAINER_XML` |
| `core/epub_generator.py:1248-1359` | `save_epub_output` / `_texts_to_page_blocks` / `save_epub_from_text` / `_find_cover` / `save_epub_from_file` |
| `core/generation/render.py:18-26,82-187` | EPUB import 与 `pack_epub` 全体（含 `../Images/` 改写、manifest、epubcheck 调用） |
| `core/epub_validator.py` | 整文件（`find_epubcheck_jar`/`validate_epub`） |
| `core/generation/cover.py` | 整文件（事实纯 EPUB 封面） |
| `pipeline.py:73-98` | `_resolve_cover`（仅 `if options.epub` 调用） |
| `requirements.txt:23-28` | `markdown>=3.5`、`latex2mathml>=3.77` |
| `tools/epubcheck/`、`build.spec:44-45,73-87` | epubcheck jar 与打包资源 |
| GUI/CLI | `gui.py:61-67,609,1041,1517-1521,2262,6828,7070`；`main.py:195,3878-3884,3934-3935,4465`；`scripts/reoutput_books.py:47,306` |

## 2. 必须保留（MD/TXT 共用，删 EPUB 不能带走）

- `core/text_utils.py`：`clean_publish_markdown`（R1-R13）、`hold_math_spans`/`release_math_spans`、`resolve_own_image_refs`/`own_image_names`/`rewrite_own_image_refs`、`strip_markdown`、`inject_heading_anchors_and_toc`/`heading_slug`、`decode_u_escapes`
- 六阶段管线 collect/polish/evidence/llm_structure/assemble 全部
- `GenerateOptions.generation_budget_sec`/`layer_cooldown_sec`（结构 LLM 预算，与 EPUB 无关）
- `core/output_identity.py` 的"一次 generate、逐格式落盘、失败不连坐"框架与 ownership 缓存
- `core/generation/metadata.py` 前 5 页作者/出版社提取（MD 报告、书名归一用），只删 OPF 消费端

## 3. 删前必须先迁移的"伪 EPUB 符号"

| 符号 | 现位置 | 消费者 | 迁移目标 |
|---|---|---|---|
| `_is_back_matter` / `_BACK_MATTER_RE` | `core/epub_generator.py:334` | `core/generation/assemble.py:16,254` | `assemble.py` 或 `text_utils.py` |
| `split_title_author` | `core/epub_generator.py:1035` | `core/generation/title.py:144` | `title.py` |
| `EpubOptions.structure`（默认 `"llm"`） | `core/epub_generator.py:73` | `core/generation/pipeline.py:63` | 内联为 `GenerateOptions.structure` 默认 |

## 4. 影响面最大的"非文件删除"改造

- `core/generation/assemble.py:428-452` 的 `delivery_verdict` 四绿 → 三绿（去 epubcheck 绿）
- 连带 `pipeline.py:459,479-483,507-508`、`gui.py:609`、`scripts/regress_v2.py:38,236`、`README.md:25`、`docs/CONTEXT_PITFALLS.md:133`
- `core/output_identity.py:17` `_FORMATS` 去 epub、`generate()` 的 `fmt=="epub"` 字节分支
- `main.py:2217,2230,2240,2265,2279-2282,2310` 的 epub 分支
