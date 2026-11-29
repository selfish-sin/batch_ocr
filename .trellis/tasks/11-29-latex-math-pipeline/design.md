# Design — LaTeX 全链路

## 0. 总原则

- **不丢内容优先于绝对正确**：拿不准边界时宁可保留 LaTeX 源码，也不删除命令。
- **公式边界只有一个实现**：`core/text_utils.py` 的 `delimit_bare_latex()`
  同时被 R10 与迁移脚本调用，禁止两处各写一套正则。
- **MathML 只依赖 `latex2mathml`**（已装 3.81.0），不引入 JS、不引入 arithmatex。
- `.md` / `.txt` 不做任何公式转义，交付 `$...$` 原文。

## 1. 解析层：`core/mineru_api.py`

### 1.1 结构字段不外泄

`_NON_TEXT_KEYS` 追加：`text_format`、`path`、`latex`、`equation`、`page_header`、
`page_footer`（后两个防同类兜底泄漏）。

### 1.2 `latex` 字段 → `$...$`

在 `_walk_text` 的 dict 分支里，`node.get("text")` 判断之后、`"content" in node`
之前插入：

```python
latex = node.get("latex")
if isinstance(latex, str) and latex.strip():
    v = latex.strip().strip("$").strip()
    return f"${v}$" if v else ""
```

放 `content` 之前：v2 行内公式条目同时带 `content` 与 `latex` 时，`latex` 才是
渲染源；`content` 可能是纯文本副本。

### 1.3 块级 equation 不出现 `$$$`

`_render_block` 第 237 行改：

```python
eq = _walk_text(b).strip().strip("$").strip()
return f"$${eq}$$" if eq else ""
```

### 1.4 单测（`tests/test_mineru_content.py` 或并入现有 mineru 测试文件）

- `{"type":"inline_equation","latex":"x^2","text_format":"latex","path":"images/a.jpg"}`
  → `"$x^2$"`
- `{"type":"equation","latex":"\\frac{1}{2}"}` 经 `_render_block` → `"$$\\frac{1}{2}$$"`
- 含 `text_format` 但不含 `latex` 的条目 → 输出中不含 `"latex"`

## 2. 清洗层：`core/text_utils.py`

### 2.1 新增共享函数

```python
def hold_math_spans(text) -> tuple[str, list[str]]
def release_math_spans(text, spans) -> str
def delimit_bare_latex(text) -> str
```

**`hold_math_spans`**：把 `$$..$$` 与 `$..$` 换成 PUA 占位符
`"\ue000{i}\ue001"`，返回 (文本, 片段列表)。

正则（顺序：先块级）：

```python
_BLOCK_MATH_RE = re.compile(r"\$\$.+?\$\$", re.S)
_INLINE_MATH_RE = re.compile(r"(?<![\\$])\$(?![$\s])[^$\n]{1,400}?(?<![\\$])\$")
```

`(?<![\\$])` 排除 `\$100`（转义美元）与 `$$` 的第二个 `$`；`(?![$\s])` 排除
`$ 100` 这类空开头。货币 `$100` 仍会被 `(?<![\\$])\$(?![$\s])[^$\n]{1,400}\$`
误配吗？`$100` 后面没有闭合 `$`，不会匹配——安全。

**`delimit_bare_latex`**：

1. 先 `hold_math_spans` 保护已定界的。
2. 删 `latex` 标记及其粘连的图片路径：
   `_LATEX_MARK_RE = re.compile(r"latex(?:images/[A-Za-z0-9._/-]+)?")` →
   替换为 `"\x00MATHEND\x00"`（临时哨兵，用于定位公式右边界）。
   ⚠️ `latex` 是英文单词，可能出现在正常英文句子里（"in latex form"）。判据：
   仅当前缀 30 字符内出现 `\` 或 `^`/`_` 才算标记。实现时用 `match` 回调判断。
3. 逐个哨兵向左扫到边界，取公式片段：
   - 边界字符集 = CJK（`\u4e00-\u9fff`）、中文标点（`\u3000-\u303f\uff00-\uffef`）、
     换行连续两次。
   - 允许跨越 `\text{...}` 内的中文？**不允许**（宁可截断，不做递归解析），
     截断后去掉首尾不配对的花括号与空白。
4. 片段判据：含 `\` 或 `^` 或 `_`，且不全是空白/标点 → 包 `$...$`；否则只删哨兵。
5. 无哨兵的裸 LaTeX：按「不含 CJK 的最大连续段」切分，段内有 `\cmd` 且括号平衡 →
   包 `$..$`；不平衡则留给旧清洗（保持原行为）。
6. 还原被保护的片段。

### 2.2 R10 改写

`_strip_latex` 拆成两个：

```python
def _strip_latex_residue(s):   # 旧逻辑原样保留，只处理「确定不是公式」的残片
def _strip_latex(s):
    s = delimit_bare_latex(s)      # 先定界 + 保护
    s, spans = hold_math_spans(s)  # 保护区间的原文
    s = _strip_latex_residue(s)    # 只清区间外
    return release_math_spans(s, spans)
```

关键：`_strip_latex_residue` 里原有的 `[_^]{...}` 展开必须保留（RSC-005 的历史修复），
但它现在只作用于区间外。

### 2.3 幂等

`delimit_bare_latex` 对已含 `$..$` 的输入：`hold` 阶段先保护，`hold` 后的文本里
没有裸 LaTeX 可包，`release` 还原 → 恒等。第二遍结果一致。

### 2.4 测试契约变更

| 测试 | 旧断言 | 新断言 |
|---|---|---|
| `test_clean_latex_remnants` | `assertNotIn("\\mathrm")` | `assertIn("$\\mathrm{\\Delta}S$")`；`100$` 仍保留 |
| `test_latex_unwrap_creates_pseudo_link` | 无 `](p.139` | 保持（R9 仍兜底），但 `$..$` 内容被保护后不再拼伪链接 |
| `test_clean_idempotent_nested_latex` | `assertNotIn("\\text")` | 改为断言幂等 + `\\text` 原样保留 |

## 3. EPUB：`core/epub_generator.py`

### 3.1 占位符隔离（必须在 markdown 之前）

在 `_chapter_to_xhtml` 里，`_extract_inline_footnotes` 之后：

```python
md, math_spans = hold_math_spans(md)
```

之后 `_md_to_xhtml5` → 语义后处理 → `release_math_spans(body_html, math_spans)`。

原因：python-markdown 会吃掉 `\{`、`\_`、`\*` 的反斜杠，也会把 `_` 当强调，
必须先隔离。

### 3.2 MathML 生成

```python
def _math_html(latex: str, display: bool) -> str:
    try:
        import latex2mathml.converter as conv
        return conv.convert(latex, display="block" if display else "inline")
    except Exception:
        return f'<span class="math-raw">{_xml_escape(latex)}</span>'
```

`latex2mathml` 输出已带 `xmlns="http://www.w3.org/1998/Math/MathML"`，无需补。

块级公式外面包一层 `<div class="math-block">`，内联直接嵌 `<math>`。

### 3.3 降级路径

`_degrade_to_safe(md, slugs)` 收到的是**未还原占位符**的 md → 会漏出 `\ue0000\ue001`。
修法：降级前先 `md = release_math_spans(md, math_spans)`（此时还原成 `$..$` 原文，
降级会把 `$` 当普通字符转义，内容不丢）。

### 3.4 CSS

`Styles/main.css` 追加：

```css
.math-block { text-align: center; margin: 0.8em 0; }
.math-raw { font-family: monospace; }
```

（若 CSS 由代码内联生成，改对应生成处。）

### 3.5 验证

`java -jar tools/epubcheck/epubcheck-5.3.0/epubcheck.jar <epub>` 必须
`No errors or warnings detected`。MathML 在 EPUB3 是合法内容模型，预期无 RSC 错误；
**这是本方案唯一的外部风险，若 epubcheck 报错，退路是只输出 `<span class="math-raw">` 文本**。

## 4. 存量迁移：`scripts/latex_delim_backfill.py`

```
python scripts/latex_delim_backfill.py                # dry-run，抽 20 页打印前后对照
python scripts/latex_delim_backfill.py --file-id 2435 --apply
python scripts/latex_delim_backfill.py --all --apply  # 42 本全量
```

- 选页：`ocr_engine='mineru'` AND (`ocr_md_text LIKE '%latex%'` OR `'%\frac%'`
  OR `'%\begin{%'` OR `'%\mathrm%'`)。
- 变换：`delimit_bare_latex()`（与 R10 同一函数），**不调用** `clean_publish_markdown`
  （清理会改动正文，超出迁移职责）。
- 写库：`Database._exec("UPDATE pages SET ocr_text=?, ocr_md_text=? WHERE file_id=? AND page_num=?")`，
  两字段同值（实测当前相同）。
- 备份：`--apply` 前若 `output/batch_ocr.backup_before_latex_backfill.db` 不存在则
  `shutil.copy2` 一份；存在则跳过并提示。
- 输出：每条改动打印 `file_id/page_num  公式数  首条公式前 60 字`；
  结尾汇总 `页数 / 公式数 / 转换失败数 / 无变化页数`。
- 幂等：对已回填的页再跑一次，`公式数` 应为 0、`无变化页数` = 总页数。

## 5. 重出

按 DB 里的 `files.path` 逐本：

```
python main.py --input "<path>" --output ./output --stages output --force --formats md,epub,txt
```

只跑 `--stages output`，不触发 OCR。42 本预计 10–20 分钟（含 EPUB 生成）。

## 6. 提交切分

| # | 内容 | 提交信息 |
|---|---|---|
| 1 | 解析层 + 单测 | `fix(mineru): 行内公式保留 $ 定界符、结构字段不再泄漏进正文` |
| 2 | 清洗层 + 测试契约更新 | `fix(clean): R10 不再破坏公式，裸 LaTeX 包成 $..$ 并保持幂等` |
| 3 | EPUB MathML | `feat(epub): 公式转 MathML，转换失败降级为原文文本` |
| 4 | 迁移脚本 + 库回填结果 | `chore(migrate): 存量 LaTeX 定界符回填（42 本 / N 页）` |
| 5 | 重出成品 + CONTEXT/坑点回写 | `docs(context): LaTeX 链路修复与坑点 86` |
