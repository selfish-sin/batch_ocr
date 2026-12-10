# MD 体例重构：目录诊断与面向 agent 的格式设计（2026-12-10）

> 需求变更背景：用户决定把 EPUB 外包给其他 agent 生成精装版。MD 的定位从"最终阅读产物"变为
> **「人类可读 + agent 可消费」的中间表示（IR）**。本文件记录目录来源排查结果与新体例设计依据。

## 一、目录（`## 书签`）从哪来——排查结论

**不是 PDF 书签，是事后扫描正文标题行生成的。**

链路：

```
evidence.collect_evidence      → 识别 PDF 印刷目录页(toc_pages) + 候选行（证据）
llm_structure + quality_gate   → LLM 产出 outline[{title, level, anchor_page}]
assemble._build_anchors        → locate_title_in_pages 在正文定位每个标题 → 章锚点
assemble.assemble_blocks       → chapters[{title, md, level, front_matter, start_page}]
render.render_markdown         → 每章渲染成 #/##/### + 标题
text_utils.inject_heading_anchors_and_toc → 扫描全文标题行 → <a id> + 文首 ## 书签
```

关键点：`inject_heading_anchors_and_toc`（`core/text_utils.py:376`）**不知道章节结构**，它只是把最终文本里所有 `#` 行扫一遍。所以目录是派生物，不是结构化数据。

## 二、目录正确性实测（231 本）

| 检查项 | 结果 | 含义 |
|---|---|---|
| TOC 链接 → 锚点存在 | **0 死链** | 链接都能跳 |
| 孤儿锚点（正文有 `<a id>` 但 TOC 无条目） | **39 本 / 1227 个** | 去重逻辑丢弃了同名标题的 TOC 条目，但正文保留标题 |
| TOC 显示名 ≠ 正文标题 | **30 本 / 72 处** | 例：TOC 显示 `一肉轮`，正文是 `一、肉轮`（去重时"升级书签名"改写了显示名） |
| TOC 标题在正文以**普通行**出现 | **151 / 231 本** | 例：`前言`、`附录`、`参考答案` 在正文里不是标题 |
| 二次调用幂等 | **False** | 嵌套两层 `## 书签` + 重复 `<a id>` |

### 根因（4 个独立缺陷）

1. **不幂等**：`_TOC_HEADER_RE`（`text_utils.py:196`）只认「目录/CONTENTS」，不认「书签」，二次调用把已生成 TOC 块当正文标题。
2. **标题降级丢 `#`**：`text_utils.py:396-398` 命中 `_looks_like_body_sentence` 时 `body_lines.append(title)`——append 的是纯 title，**丢掉了 `#` 前缀**，章节标题变成普通段落。
3. **去重只保留首次**：`seen_norms` 让同名标题只有第一条进 TOC，后续标题正文保留但无锚点 → 孤儿锚点 + TOC 缺条目。
4. **显示名被改写**：`if len(title) > len(first["title"]): first["title"] = title` 升级书签名，导致 TOC 显示名与锚点处实际标题不一致。

### 对 agent 消费的影响

- 目录**无层级语义**（靠缩进猜）、**无页码**、**无稳定 ID**（slug 是中文，URL 编码后不稳定）。
- 目录与正文**不是一一对应**，agent 生成的 nav 会与实际章节错位。
- 章节边界只能靠 `#`/`##` 标记推断，而 level 由 `render_markdown` 重排（`ch.get("level")`），与结构层 level 可能不一致。

## 三、元数据可用字段（front matter 数据源）

已确认 `pipeline` 在 render 前已备齐：

| 字段 | 来源 |
|---|---|
| `title` / `author` | `title_info = resolve_book_title(filename, llm_book_title)`（`pipeline.py:353`） |
| `author` / `publisher` / `year` / `isbn` / `contributor` | `metadata = extract_metadata(text)`（`metadata.py:55-167`） |
| `chapters[{title, start_page}]` | `report["chapters"]`（`pipeline.py:417`） |
| `outline_final` | `report["outline_final"]`（`pipeline.py:414`） |
| 页数 | `len(page_blocks)` / `report["recognition"]` |

**页边界在切章时丢失**：`_slice_md`（`assemble.py:185`）用 `"\n\n".join(parts)` 拼接多页，页号未保留。要输出页码锚点需在拼接时插入标记（`pb.get("page_num")` 可取）。

## 四、新体例设计

### 4.1 目标

1. **人类可读**：普通 Markdown 阅读器直接打开就是好读的文档。
2. **agent 可消费**：元数据、章节边界、页码、目录都是显式结构化数据，不靠猜。
3. **不冗余**：不引入 agent 用不上的字段。

### 4.2 结构

```markdown
---
title: 内科学
author: 潘涛，戴爱国 主编
contributor: ""
publisher: 中国中医药出版社
year: 2021
isbn: 978-7-5132-6789-2
language: zh-CN
pages: 407
chapters: 24
generator: batch_ocr
rules_version: 8
---

## 目录

<!-- toc:begin -->
1. [前言](#ch-000)
2. [第一篇 绪论](#ch-001)
3. [第二篇 呼吸系统疾病](#ch-002)
<!-- toc:end -->

---

<a id="ch-000"></a>
# 前言

<!-- page:12 -->
正文段落……

<!-- page:13 -->
继续正文……

[^1]: 脚注内容

![图 2-1-1 呼吸系统解剖](images/abc123.jpg)

<a id="ch-001"></a>
# 第一篇 绪论

<!-- page:18 -->
……
```

### 4.3 各要素设计理由

| 要素 | 作用 | agent 消费方式 |
|---|---|---|
| **YAML front matter** | 书级元数据显式化 | 直接映射 OPF `dc:title/creator/contributor/publisher/date/identifier/language` |
| **稳定章节 ID** `ch-NNN` | 替代中文 slug | 稳定引用、URL 安全、重出不变 |
| **`<!-- page:N -->`** | 页码锚点 | 生成 page-list 导航；校对定位；精装 EPUB 的页码跳转 |
| **TOC 边界注释** `toc:begin/end` | 目录可精确定位 | 整体提取或替换，不靠解析列表缩进 |
| **TOC 显式序号** | 消除缩进歧义 | 直接映射 nav `<ol>` |
| **目录由 chapters 生成** | 不再事后扫描 | 零孤儿锚点、零显示名不符、零降级标题 |

### 4.4 目录生成方式变更

- **主 TOC**：由 `assembled["chapters"]`（含 `title`/`level`/`front_matter`/`start_page`）直接生成，ID 用 `ch-{序号:03d}`。不再扫描文本。
- **章内小节**：正文里的 `###` 仍需锚点，保留扫描逻辑但**限定在章内**，且修掉 §二 的 4 个缺陷（幂等、保留 `#`、不去重丢条目、显示名不改写）。
- **自检**：生成后校验每条 TOC 链接都有对应 `<a id>`；不通过则降级为不输出 TOC 段。

### 4.5 语义元素约定（agent 映射 EPUB3）

| Markdown | EPUB3 映射 |
|---|---|
| `#` / `##` / `###` | `<h1>`/`<h2>`/`<h3>` + nav 层级 |
| `[^N]` + 章末 `[^N]:` | `epub:type="noteref"` + `<aside epub:type="footnote">` |
| `![alt](images/x.jpg)` | `<img>` + manifest；**alt 必须非空** |
| `\| a \| b \|` 表格 | `<table>` + `<caption>`（表题行约定） |
| `> 引用` | `<blockquote>` |
| `$...$` / `$$...$$` | MathML |
| `<!-- page:N -->` | page-list / 校对定位（渲染时忽略） |

### 4.6 派生格式

- **TXT**：`strip_markdown` 需跳过 front matter、HTML 注释（锚点/page）、保留正文。
- **PDF**（`core/pdf_generator.py` 已有书签能力）：从结构化 chapters 取书签，不再扫文本。

## 五、代价与风险

| 项 | 评估 |
|---|---|
| 文件体积 | page 锚点每页约 15 字符；407 页书 +6KB（<0.5%），可接受 |
| 存量 583 本 | **不重出**，新体例只对新生成/主动重输出的书生效 |
| `strip_markdown` 需改造 | 必须正确跳过 front matter 与注释，否则 TXT 出现 YAML 噪声 |
| 目录生成方式变更 | 属架构改动（不再扫描），需完整回归 |
| front matter 字段缺失 | 抽不到时留空字符串，不写 `null`，避免 agent 解析分歧 |
| 与现有 `## 书签` 习惯 | 标题改为 `## 目录` + 边界注释；旧成品不受影响 |
