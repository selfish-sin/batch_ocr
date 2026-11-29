# LaTeX 公式全链路修复：解析保留、清洗保护、EPUB MathML 渲染、存量回填

## Goal

MinerU 云端已经把公式以 LaTeX 返回，成品里却是一堆被打碎的残骸。修复后：
数学/技术书的公式在 `.md` 里是规范的 `$...$`，在 EPUB 里是原生 MathML（EPUB3 支持，
不依赖 JS），存量 42 本不重跑 OCR 也能恢复。

## 背景（2026-11-29 实测，不是推测）

### 云端没问题

`pages` 表 `ocr_engine='mineru'` 的 30799 页中：

| 特征 | 页数 |
|---|---|
| `ocr_md_text` 含 `\begin{...}` | 884 |
| 含 `\frac` | 1076 |
| 含 `\mathrm` | 539 |
| 含 `latex` 字样 | 1652 |
| 含 `$` | **0** |
| 涉及文件 | **42 本** |

`ocr_engine='pdf_text'` 的 365 页 LaTeX 数量为 0 —— 证明公式来自 MinerU 云端，不是
PDF 文字层残片。头部文件：2438 解析数论史 466 页、1080 号 463 页、2435 泛函分析 375 页。

### 程序三处把它弄坏

**① `core/mineru_api.py:_walk_text` 泄漏结构字段、丢失定界符。**
`_NON_TEXT_KEYS`（第 131 行）没排除 `text_format` / `path`，dict 兜底分支
（第 157-158 行）把结构字段当正文拼进结果。本地复现：

```python
>>> _walk_text({"type":"equation","latex":"\\begin{array}{l}x\\end{array}",
...             "text_format":"latex","path":"images/07189c76.jpg"})
'\\begin{array}{l}x\\end{array}lateximages/07189c76.jpg'
```

与库里实测样本 `\ast \qquad ... \astlateximages/07189c76` 完全同型。

同时：v2 的行内公式条目不是 `type == "equation"` 块，走不到 `_render_block`
第 237-239 行的 `$${}$$` 分支，所以 `$` 从源头就没生成。库里 mineru 页 `$` 计数为 0
与此一致。

**② `core/text_utils.py:_strip_latex`（R10）把 LaTeX 当噪声破坏性删除。**
`\in` / `\leq` / `\sum` / `\subset` 整条删掉，`\frac{a}{b}` 变 `a{b}`。
成品 `output/books/markdown/泛函分析 第6版 (吉田耕作).md` 18080 行里 2662 行以
`latex` 结尾，正文已不可读：

```
{于} Y _ {1}  f (X), Y _ {1} = f (f ^ {- 1} (Y _ {1}));  {对于} X _ {1}  X, X _ {1}  f ^ {- 1} (f (X _ {1}))latex
G ^ {(_ {0})} = \{x; x = _ {  A} x _ {}  {且其中} x _ {_ {0}}  G _ {_ {0}} \}latex
```

**③ `core/epub_generator.py:_MD_EXTENSIONS`（第 777 行）没有公式渲染器。**
即使保住 `$$...$$`，python-markdown 也会原样输出美元符号，阅读器里看到的还是源码。

### 可行性已实测

- `latex2mathml 3.81.0` 本机已装，离线转换正常（`\frac` / `\begin{array}` / `\sum`
  都正确产出 `<math>`）。
- 存量回填：按残留 `latex` 标记反向截取公式范围，在 2435 + 2438 两本上实测
  **5910 条转换成功、44 条失败（`\end{array}` 残缺）、75 条纯文本**，成功率约 98%。

## Requirements

1. **解析层**：`_walk_text` 遇到 `latex` 字段时输出 `$...$`；`text_format` / `path` /
   `latex` 一律不得作为正文进入结果。块级 `equation` 仍输出 `$$...$$`（不得出现
   `$$$`）。
2. **清洗层**：`clean_publish_markdown` 的 R10 不再破坏性删除 `$...$` / `$$...$$`
   区间内容；区间外无定界符的裸 LaTeX 残片，能安全截出范围且可转换的包成 `$...$`，
   否则维持原有清理。函数必须保持幂等（现有契约：adapter + 输出层各清一遍结果一致）。
3. **输出层（.md/.txt）**：公式以 `$...$` / `$$...$$` 原文交付，可被 Typora/Obsidian
   渲染，纯文本下也可读。
4. **EPUB 层**：数学片段转成 MathML（`<math>` / `<math display="block">`），
   不引入 JS；转换失败降级为转义后的原样文本 + `class="math-raw"`，内容一个字不丢。
   必须在 markdown 转换**之前**用占位符隔离，避免 python-markdown 把 `\{` `\_`
   当转义吃掉。
5. **存量迁移**：`scripts/` 下提供一次性回填脚本，默认 dry-run 打印样本，`--apply`
   才写库；写库前自动备份 `output/batch_ocr.db`。同时更新 `ocr_text` 与
   `ocr_md_text`（实测两字段内容相同，只改一个会导致下次 OCR 覆盖时不一致）。
6. **重出**：迁移后只重出这 42 本的 `--stages output`，不重跑云端 OCR（不花额度）。
7. **诊断留存**：MinerU 原始 `content_list` 解析后即丢弃、磁盘上无从回查，本次迁移
   只能反推结构。顺带把原始 JSON 落盘一份（可选，由用户决定是否纳入本任务）。

## Acceptance Criteria

- [x] `_walk_text` 对含 `latex` 字段的条目返回 `$...$`，对含 `text_format`/`path`
      但不含 `latex` 的条目不再泄漏这两个字段值。
- [x] 新增单测覆盖：行内公式、块级 equation（断言 `$$..$$` 且不含 `$$$`）、
      结构字段不泄漏。
- [x] `clean_publish_markdown("熵变 $\\mathrm{\\Delta}S$")` 保 `\\mathrm{\\Delta}S`
      原样；`\\frac{a}{b}` 不再变 `a{b}`；货币 `$100` 不动；两遍清洗结果一致。
      （唯一非幂等 1 页 fid 1080 p338 已复验为**改造前既有**的 R12 `&` 二次转义，旧代码输出相同）
- [x] 现有 3 条 LaTeX 契约测试按新契约更新（`test_clean_latex_remnants` /
      `test_latex_unwrap_creates_pseudo_link` / `test_clean_idempotent_nested_latex`）。
- [x] EPUB：泛函分析单本重出后 `epubcheck` 报 `No errors or warnings detected`，
      且 `chapter-*.xhtml` 里存在 `<math` 标签；解压后抽查一条公式与库里 LaTeX 一致。
- [x] 迁移脚本 dry-run 在 2435 上抽 20 页人工核对：公式边界正确、无中文被卷进
      `$...$`、无 `lateximages/` 残留。
- [ ] 迁移后 42 本重出，随机抽 3 本：`.md` 里 `\frac` / `\begin` 数量与迁移前库内
      一致；`latex` 字样计数为 0。
      ▶ 已完成 3 本验收（泛函分析/高观点下的初等数学/解析数论史，overall pass + epubcheck 0 错 0 警），
      其余 45 本成品仍是旧版；库已回填，`--stages output --force` 可零额度重出（等用户决定批量跑）。
- [x] `python -m pytest tests/ -q` 全绿；`tests/generation` 全绿。

## Notes

- 用户已确认走 M 级流程，并选择「四层全做 + 存量迁移，先抽样 20 页核对再全量重出」。
- 本项目为单人自用工具，不追求 100% 公式还原；边界错误按「不丢字、可读」优先于
  「绝对正确」。
- 93 页存在无 `latex` 标记的裸 LaTeX（如 `\frac{1}{2}` 直接嵌在正文里），回填启发式
  无法可靠定界，本次只保证它们不再被 R10 撕碎（能截出安全范围就包 `$..$`）。
