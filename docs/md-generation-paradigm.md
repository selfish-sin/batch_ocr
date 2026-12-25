# MD 生成体例（agent 可消费的中间表示）

> 2026-12-10 起，EPUB 生成从主流程下线，改为基于 MD 的外部转换；
> 2026-12-26 起由本项目自带转换器 `scripts/build_epub.py`（Pandoc 路线，见 §九）承接。
> 本文件是 MD 的**格式契约**：人类可直接阅读，agent 可稳定解析并映射到 EPUB3。
> 实现：`core/generation/render.py`、`core/generation/assemble.py`、`core/text_utils.py`。
> 存量 583 本旧成品**不重出**，新体例只对新生成/主动重输出的书生效。

## 一、文件骨架

```markdown
---
title: "内科学"
author: "潘涛，戴爱国 主编"
publisher: "中国中医药出版社"
year: "2021"
isbn: "978-7-5132-6789-2"
language: "zh-CN"
pages: 407
chapters: 24
generator: "batch_ocr"
rules_version: 9
---

## 目录

<!-- toc:begin -->
1. [前言](#ch-000)
2. [第一篇 绪论](#ch-001)
    1. [第一章 呼吸系统](#ch-001-001)
3. [第二篇 循环系统](#ch-002)
<!-- toc:end -->

---

<a id="ch-000"></a>

## 前言

<!-- page:1 -->
正文段落……

<!-- page:2 -->
继续正文……

<a id="ch-001"></a>

# 第一篇 绪论

<!-- page:18 -->
……
```

## 二、front matter 字段契约

| 字段 | 类型 | 来源 | 说明 |
|---|---|---|---|
| `title` | string | 书名归一（LLM + 规则） | 与输出文件名无关（文件名按源文件，归属稳定） |
| `author` | string | 版权页 / LLM | 抽不到**省略该行**（不写 `""`、不写 `null`） |
| `contributor` | string | 版权页译者 | 同上 |
| `publisher` / `year` / `isbn` | string | 版权页前 5 页 | 抽不到**省略该行**，绝不猜 |
| `language` | string | 固定 `zh-CN` | |
| `pages` | int | 页块数（空白页不计） | 不等于 PDF 总页数；页范围以 `<!-- page:N -->` 为准 |
| `chapters` | int | 结构化章数 | |
| `generator` | string | 固定 `batch_ocr` | |
| `rules_version` | int | `OUTPUT_RULES_VERSION` | 清洗/渲染规则版本；变化即缓存失效 |

序列化约束（`render_front_matter`）：字符串一律双引号并转义 `` `"` 与换行；整数裸写；
字段顺序固定为表中顺序；**空字符串（抽不到）的字段整行省略**（rules_version 9 起，不写 `""`
也不写 `null`；旧产物可能仍含空串，消费方按「缺失 = 空」处理）。**不引入 PyYAML 依赖**，
手写序列化，`yaml.safe_load` 可解析（有单测）。

## 三、章节与锚点

- 章 ID：`ch-{i:03d}`（按 `assembled["chapters"]` 顺序，i 从 0 起），锚点写作
  `<a id="ch-000"></a>`，与紧随其后的章标题行之间**必须隔一个空行**
  （rules_version 9 起；否则 CommonMark type-7 HTML 块会把标题行吞成 HTML 文本）。
  小节锚点同理：`<a id="ch-NNN-MMM"></a>` 空一行后再接小节标题。
- 章内小节 ID：`ch-{i:03d}-{j:03d}`（j 从 1 起，按出现顺序）。同名小节不去重，各得唯一 ID。
- 标题层级：`#`/`##`/`###` 由结构层 `level` 映射；前言/整本一章用 `##`。
  正文里被识别为「正文句/页码噪声/目录头」的行保持原样，不加锚点、不进目录。
- 页码锚点：`<!-- page:N -->` 插在每页正文之前（N = PDF 页码）。生成时渲染器忽略，
  供 agent 生成 page-list / 校对定位；字数守恒已剔除锚点字符，不影响交付判定。
- **一页多锚点是正常的**：页被章边界切开时，每个片段各带一次 `<!-- page:N -->`
  （同一页上有多个章锚点时会有 3~4 次）。生成 page-list 取每页**首次出现**；
  锚点序列保证单调不减。被跳过的页（目录页/图表占位页/空页）不出现锚点。

## 四、目录

- 位置固定：front matter 之后、正文之前；标题固定 `## 目录`。
- 边界注释 `<!-- toc:begin -->` / `<!-- toc:end -->` 包住条目，整体提取或替换不靠猜缩进。
- 条目格式：`{缩进}{序号}. [{标题}](#{锚点ID})`，缩进 4 空格/层，序号按层重新计数。
- **由结构化 chapters + 章内小节直接生成**，不扫描全文；因此：
  - 每条链接必有对应 `<a id>`（自检不过则整段目录不输出，只留空边界注释）；
  - 目录显示名与正文标题逐字一致（不做「升级书名」改写）；
  - 同名标题各得唯一 ID，不再出现孤儿锚点。
- 条目上限 500：超出只截目录列表并附一行 `> 目录条目过多…` 提示，正文锚点照旧全加。
  该提示行在 `<!-- toc:begin/end -->` **块内**，按条目解析时跳过 `>` 开头的行。

## 五、语义元素 → EPUB3 映射

| Markdown | EPUB3 |
|---|---|
| `#` / `##` / `###` | `<h1>`/`<h2>`/`<h3>` + nav 层级（按 `ch-*` 锚点） |
| `[^N]` + 章末 `[^N]:` | `epub:type="noteref"` + `<aside epub:type="footnote">` |
| `![alt](images/x.jpg)` | `<img>` + manifest；**alt 必须非空**（本项目的 alt 来自图注/文件名） |
| `\| a \| b \|` 表格 | `<table>` + `<caption>`（表题行紧随表格上方） |
| `> 引用` | `<blockquote>` |
| `$...$` / `$$...$$` | MathML（LaTeX 原文保留，转换失败降级原文） |
| `<!-- page:N -->` | page-list / 校对定位（渲染时忽略） |
| front matter | OPF `dc:title/creator/contributor/publisher/date/identifier/language` |

## 六、清洗规则顺序与幂等约束

`clean_publish_markdown` 是**唯一清洗出口**（每章一次；adapter 入库前与输出层各跑一遍，
结果必须一致）。顺序不可随意调整：

| 规则 | 内容 | 顺序约束 |
|---|---|---|
| R1 | 删源文件元数据 JSON/英文说明 | 最先 |
| R0b | HTML 注释（`<!-- page/toc -->`）整段隔离 | 早于 R6/R4/R12，收尾还原 |
| R6 | `$\textcircled{N}$` → `[^N]` | 早于公式隔离 |
| R0 | 公式定界 + `hold_math_spans` 整段隔离 | 早于 R3/R4/R12 |
| R2 | 删来源链接行 | |
| R3 | 删图片死链占位；自有 `images/<sha>` 先摘出再放回 | 早于 R4 |
| R3.5/R3.6 | HTML 表格 / `<fcel>` 方言 → markdown 表格 | 早于 R4/R12 |
| R4 | 去块级/内联 HTML 标签留内容 | |
| R5/R7/R8 | 目录点引线、接页标记、孤立页码 | |
| R14 | 无定义的 `[^N]` 回退印刷体圈码 | R9 之前 + 收尾补跑 |
| R15 | 跨页重复页眉/刊头/水印/装饰页码 | |
| R10 | 公式区间外的 LaTeX 残片 | |
| R0' | 补定界（标签去掉后暴露的公式） | |
| R9 | 伪链接去语法留文字 | R10 之后 |
| R11/R12/R13 | 控制字符、裸尖括号、空标题 | |
| R16 | >2000 字超长行按句切段 | 最后 |

**幂等**：`clean_publish_markdown(clean_publish_markdown(x)) == clean_publish_markdown(x)`。
新增规则必须补幂等用例；`OUTPUT_RULES_VERSION` 变更会进输出指纹，触发缓存失效。

## 七、TXT 派生

`strip_markdown` 先去文首 front matter（只认 `---` + `key: value` + `---`）与 HTML 注释，
再去标题/链接/图片/强调语法。**TXT 首行不能是 `---`**，也不出现页码/目录注释。

## 八、已知限制

- 目录上限 500 条：金融学等书的结构层产出 1600+ 个碎片章，截断只是止血；
  根因在结构层（章内 `##` 被当章切），未在渲染层合并。超限时正文锚点照旧全加，
  因此「孤儿锚点」（有 `<a id>` 无目录链接）是截断的预期结果，不是缺陷。
- **远程图片链接与空 alt**：`u2-ocr` 引擎返回的是云端签名 URL（`https://…aliyuncs.com/…`），
  不是本地 `images/<sha>`，清洗层只收口自有图片、不删远程链接；这类图无 alt 且 URL 会过期。
  属引擎层数据问题（该引擎未落本地图片），未在渲染层处理；agent 转换时按普通外链对待。
- 存量 583 本旧 MD 仍是「`## 书签` + 中文 slug」体例，不重出；新体例只影响新产物。
- `core/pdf_generator.py` 是历史遗留的独立文本 PDF 生成器（无调用方），未随本次体例改造。

## 九、EPUB3 生成（Pandoc 路线，2026-12-26）

`scripts/build_epub.py` 把新体例 MD 转成 EPUB3（本机 Pandoc 3.10 渲染，CSS = `scripts/epub_style.css`）：

```powershell
python scripts/build_epub.py "output/books/markdown/萨特的世纪 哲学研究.md"   # → output/books/epub/萨特的世纪 哲学研究.epub
python scripts/build_epub.py a.md b.md -o output/books/epub --check            # 批量 + EPUBCheck 5.3.0
python scripts/build_epub.py a.md -o a.epub --json                             # 单本指定输出文件
python scripts/build_epub.py --sync -j 4 --check                               # 增量同步新体例 MD（跳过旧体例与未变更书）；支持 --force / --cover <IMAGE>
```

转换器做的事（薄预处理，不 fork 第三方打包器）：

| MD 体例 | EPUB3 处理 |
|---|---|
| `---` front matter | 映射 OPF：title / author→creator / contributor / publisher / year→date / isbn→identifier（空则省略，无 identifier 时 Pandoc 自动 UUID）/ language→lang；pages/chapters/generator/rules_version 不输出 |
| `## 目录` + `<!-- toc:begin/end -->` | 删除，改由 Pandoc `--toc --toc-depth=3` 生成 nav；**目录深度（4 空格/层）回写为标题层级**（depth 0→`#`、1→`##`、2→`###`），避免前置章 `## 前言` / 全 `##` 书触发 Pandoc 的隐式书名 H1 |
| `<a id="ch-NNN"></a>` + 标题行 | 合成 `## 标题 {#ch-NNN}` 标题属性（旧产物锚点后无空行、rules_version 9 起空一行都认）；**标题前后强制空行**（Pandoc blank_before_header 缺空行会并进上一段）；非锚点的 `# …` 正文行转义为字面文本（防假目录项）；`--from markdown-smart` 保住原文直引号不转弯引号 |
| 标题后紧跟同文段 | 整段与标题去空白标点后完全相等 → 删该段（全量实测 71/852 个标题重复，删后 0） |
| `<!-- page:N -->` | `<div class="pagebreak" id="page-N" epub:type="pagebreak" role="doc-pagebreak" title="N">`（同页重复只留首次），并在 `nav.xhtml` 补 `epub:type="page-list"` 导航（Pandoc 不自己产） |
| `\| a \| b \|` 表格 | Pandoc 原生 `<table>`；OCR 残留的原始 HTML `<table>` 与游离 `<tr>` 行复用 `core.text_utils.html_table_to_markdown` 转表后进包 |
| `$...$` / `$$...$$` | `--mathml` → MathML；预处理 `normalize_math`：删 `$\underset{\cdot}$` 着重号垃圾（海德格尔文集 3301 处）、trim 定界符内侧空白（`$ ^{①} $`→`$^{①}$`）、去悬空 `^`/`_`（`\mathrm{HCO}_3^`）、纯中文公式去定界符；仍解析失败的畸形 LaTeX 由 Pandoc 降级为原文（全量残余字面 `$` 517 处，占公式 ~0.5%） |
| nav 标题里含公式 | 给 OPF 的 nav item 补 `properties="mathml"`（Pandoc 漏标 → 否则 OPF-014，论精神实测） |
| `![alt](images/x.jpg)` | `--resource-path`＝MD 所在目录，图片进 `EPUB/media/` |
| 伪链接 `[字](非URL非锚点)` | 去语法留文字 `字（…）`（防 RSC-007 死链；外链与有效 `#锚点` 保留） |
| `> 引用` / 粗体 / 外链 / 列表 | Pandoc 原生 |
| 章拆文件 | `--split-level=2`：depth 0/1 各起一个 xhtml；`###` 小节留在章内 |
| 每个 xhtml 的 `<head>` | 补 `<meta name="viewport" content="width=device-width, initial-scale=1.0" />`（手机浏览器 / WebView 阅读器按设备宽度排版） |
| 旧体例 MD（无 `generator: "batch_ocr"`） | 拒绝并抛 `UnsupportedMarkdown`（存量 583 本不重出） |

**成品安全**：构建先写目标目录下的临时文件 `.epubbuild-*.epub`，Pandoc → page-list →（`--check` 时）EPUBCheck 全部通过才 `os.replace` 成目标文件；任何一步失败只清理临时文件，**已有同名 EPUB 原样保留**（`output/books/epub/` 里另有 491 个旧流程 EPUB）。

**已知边界**：

- 不把页底 `① 注文` 结构化弹注脚（新体例 `[^N]:` 定义数为 0；若存在定义行由 Pandoc 原生转 footnote）。
- 远程图片 URL（u2-ocr 签名链接）构建时会联网抓取，过期/失败则缺图。
- 默认不嵌字体（CSS 用系统宋体栈）；`--embed-font` 为可选参数。
- 本机 Java 读不了中文路径：`--check` 会先把 EPUB 复制到纯 ASCII 临时目录再交 EPUBCheck。
- 2026-12-26 全量 28 本新体例 MD 实跑：EPUBCheck 5.3.0 **28/28 0 错 0 警 0 infos**（`--check` 现同时要求 warnings=0）；目录 25/28 与 MD `## 目录` 逐条一致（2 本 MD 目录本身有跨层缩进 2 无父级、1 本标题内 `$ ^{①} $` 在 nav 渲染成上标 ①）；page-list 9973 个页码锚点 28/28 与 MD 一一对应且升序；标题重复段 71→0；新增 `tests/test_build_epub.py`（26 例）。
