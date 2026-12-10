# 技术设计：删除 EPUB + MD 范式重构

## 1. 目标形态

```
GenerateOptions(formats=md|txt)
  └─ pipeline.generate()                     # 六阶段只跑一次
       ├─ ① collect  (output_manager._collect_page_blocks)
       ├─ ② polish
       ├─ ③ evidence
       ├─ ④ llm_structure  (含 level 3)
       ├─ ⑤ assemble       (delivery_verdict = 三绿；readiness 只进报告)
       └─ ⑥ render
            ├─ render_markdown  -> clean_publish_markdown(R1-R16) -> TOC 两遍
            └─ render_txt       -> strip_markdown（MD 派生，不注入 TOC）
```

删除后 `pipeline.generate()` 返回 `{"md", "txt", "report"}`，不再有 `"epub"` 键。

> **复查纠错（2026-12-10）**：本文件初稿有三处设计错误，已按 `research/review-corrections.md` 修正——
> ① 交付门不得新增判死指标（违反既有契约）；② 脚注修复原拆成 R14 + R17，实测后合并为「R14 圈码回退」一条（见 §3.1 修订说明）；③ TOC 幂等性须先修。
> 切片顺序见 §7。

## 2. 模块边界

### 2.1 删除清单

| 文件/区块 | 处理 |
|---|---|
| `core/epub_generator.py` | 删除；先迁出 §2.2 三符号 |
| `core/epub_validator.py` | 删除 |
| `core/generation/cover.py` | 删除（封面仅服务 EPUB） |
| `core/generation/render.py:18-26,82-187` | 删 import 与 `pack_epub`，保留 `render_markdown`/`render_txt` |
| `core/generation/pipeline.py:73-98` | 删 `_resolve_cover`；`GenerateOptions.epub`/`epub_options`/`cover_path` 删除 |
| `core/generation/assemble.py:428-452` | `delivery_verdict` 去 epubcheck 绿 |
| `core/output_identity.py:17,229-274` | `_FORMATS` 去生成语义；`generate()` 删 `fmt=="epub"` 字节分支 |
| `main.py:195,2199-2201,2217,2230,2240,2249,2265,2279-2281,2310,2318,3879-3884,3935,4334,4465` | 删死导入、epub 分支、返回键、白名单、help、labels、汇总打印 |
| `gui.py:61-67,609,1041-1055,1518-1521,2262,3726-3727,4782-4783,6828-6829,6911-6914,6916-6927,6940-6944,7071-7073` | 删 `HAS_EPUB_LIB`、三处勾选框、封面开关、复核文案；历史路径映射保留 |
| `scripts/reoutput_books.py`、`regress_v2.py`、`health_report.py`、`package_release.py`、`verify.ps1`、`latex_delim_backfill.py` | 删/改 EPUB 相关默认值与体检项 |
| `tools/epubcheck/`、`build.spec:44-45,73-87`、`requirements.txt:23-28` | 删资源与依赖 |

### 2.2 迁移清单（必须先于删除完成）

| 符号 | 源 | 目标 | 验证 |
|---|---|---|---|
| `_is_back_matter`/`_BACK_MATTER_RE` | `epub_generator.py:334` | `assemble.py` 顶部（或 `text_utils.py`） | `assemble` 单测不变 |
| `split_title_author` | `epub_generator.py:1035` | `title.py` | `test_title.py` 不变 |
| `EpubOptions.structure` 默认 | `epub_generator.py:73` | `GenerateOptions.structure` 默认 `"llm"` | `pipeline.py:63` 行为不变 |
| `_extract_inline_footnotes` | `epub_generator.py:558` | **不迁移**（见 §3.1 修订说明：实测否决） | — |
| `_annotate_semantic_blocks` | `epub_generator.py:670` | `text_utils.py`，仅 `structure=="textbook"` 生效 | 教材样书验证 |

> **R17（裸圈码归一）已取消**，R14 由「抽定义」改为「无定义回退成印刷体圈码」——依据见 §3.1 修订说明。

> `tools/epubcheck` 的 git 跟踪状态：只有 `下载.sh` 被跟踪，`epubcheck.jar`（1.2MB）不在 git。删除时按 `cleanup-policy.md` 判定，不走 `git rm`。

### 2.3 历史只读兼容

- `output_identity._FORMATS` 保留 `"epub": "epub"` 仅用于：`migrate_legacy_layout`、历史台账展示、占名检查。生成入口的 `formats` 白名单不再包含 epub。
- `output/books/epub/`、`output/.output-ownership/index.json` 的 `formats.epub` 记录不改不删。
- `gui.py` 历史页 `_HISTORY_OUTPUT_SUBDIR` 保留 epub 映射，仅用于显示旧成品。

## 3. MD 清洗范式设计（R14-R16 + TOC）

### 3.0 前置：TOC 幂等性修复（既有 bug，独立切片）

实测 `inject_heading_anchors_and_toc` 连续调用两次会产出**嵌套两层 `## 书签` + 重复 `<a id>`**（`IDEMPOTENT: False`）。根因：`_TOC_HEADER_RE`（`core/text_utils.py:196`）只认「目录/CONTENTS」，不认「书签」，二次调用会把已生成的 TOC 块当正文标题重新处理。

必须先修（与删 EPUB 无关，属既有缺陷）：

- `_TOC_HEADER_RE` 增加「书签」；或函数入口检测到已存在 `## 书签` 块则直接返回 `(text, [])`。
- 幂等断言进 `test_publish_clean.py`。

### 3.1 顺序约束

现有 R1-R13 顺序不变，新增规则插在**不破坏公式保护**的位置：

```
R1 元数据 → R6 圈码($\textcircled{N}$→[^N]) → 公式定界+保护
  → R2/R3/R3.5/R3.6/R4/R5/R7/R8
  → R14 无定义 [^N] 回退成印刷体圈码（①/㉑/（40））
  → R15 页眉页脚（间隔均匀的重复行 + 装饰页码）
  → R10/R0'/R9/R11/R12/R13
  → R16 超长行重排（>2000 字，最后做，避免破坏表格/公式）
  → 还原公式 → R14 补跑（公式隔离里藏着的 [^N]）
```

#### 修订说明（2026-12-10，实测后推翻原方案）

原方案是「R14 迁 `_extract_inline_footnotes` 抽行内定义为章末脚注」+「R17 行首裸圈码转 `[^N]`」。对存量 583 本实测后两条都不成立：

| 实测 | 数字 | 结论 |
|---|---|---|
| `[^N]` 引用总数 | 65443 处 / 216 本 | — |
| 其中已有 `[^N]:` 定义行 | **0** | MD 侧从来没生成过定义，全是悬空引用 |
| 引用后紧跟文本的首字 | `，`3727 / `这`2389 / `在`2313 / `的`1277 / `因`854 | 是正文续句，不是注释内容 |
| 引用后紧跟引文标记（参见/引自/同上） | **5 处 / 3 本** | 真·行内注释几乎不存在 |
| 行首裸圈码行（>10 字） | 31194 行 / 241 本 | — |
| 行首裸圈码里像词解/书目的 | 抽样全部 | 【词解】词条、参考书目、列表项，是**可见正文** |
| 全书级「引用↔行首注释」编号配对 | 仅 48/409 本 | 编号逐条重启，配对不可靠 |

因此：抽定义会把正文搬去章末（65443 处误伤），行首转脚注会把【词解】藏起来且撞 ID。**最终规则：只回退、不抽定义。**

- **R14（改）**：`revert_undefined_footnote_refs()` —— 有 `[^N]:` 定义的引用保留（将来喂了定义仍能渲染脚注），没有定义的回退成印刷体圈码；>35 用 `（N）` 兜底。位置两处：R8 之后一次（赶在 R9 伪链接之前），公式还原后再补一次（`[^1]` 的 `^1` 会被裸公式定界当上标隔离，存量实测漏 3775 处）。
- **R15**：`strip_repeated_page_headers()` —— 4-40 字、非 Markdown 结构、出现 > max(20, 行数×0.5%)、**中位间隔 ≥20 行**且 MAD/中位 ≤0.15 的重复行，删第 2 次起（首现保留，多是真书名/章名）；装饰页码 `· 207 ·` 与行内连排页码 `·201·201·…` 直删。频次阈值随文档长度变化，第二遍清洗可能再删一批页眉（只多删页眉、不碰正文；实测 583 本仅 1 本触发，第二遍后稳定）。
- **R16**：`reflow_long_paragraphs()` —— 单行 >**2000** 字、不含表格管道/公式占位符、非结构行、含句末标点，按 `。！？!?` 切句后累积到 ≥300 字落段；单句 >2000 时再按 `；;` 细分。
- **幂等**：R14-R16 必须二次调用无变化（`test_publish_clean.py` 加断言）。

#### R15/R16 阈值实测（2026-12-10，两处都推翻初稿）

| 实测 | 数字 | 结论 |
|---|---|---|
| `Anmerkungen.` 重复 | 6132 次 / 1 本 | **不是页眉**，是德语词典每个词条的「注释」小节标题，删了毁结构 |
| 高频重复短行 Top | `一、概说`(86) `【诊断】`(55) `(一) 选择题`(213) `答案：C。`(658) | 全是教材小节/答案键，按频次删会毁书 |
| 加「中位间隔 ≥20 + cv ≤0.15」后 | 27 条 / 4609 行 | 全是书名/刊头/水印（`The Phenomenology of Spirit`、`★戳我就能知道这是谁★`） |
| 500-2000 字长行 | 27918 行 / 435 本 | 抽样是学术书正常长段落，切开等于重排作者段落结构 |
| >2000 字长行 | 153 行 / 26 本 | 句号密度 80-1251，是 OCR 并段产物；R16 实际切 84 行（其余含表格/公式/无标点） |
| 行内连排页码 `·201·201·…` | 971 次 / 1 本（牛津法律理论词典） | 页脚页码被灌进正文，单独正则直删 |

### 3.2 TOC 两遍生成

```
pass1: 扫描标题 → 过滤(_PAGE_NOISE_RE/_looks_like_body_sentence) → 生成 slug 表
pass2: 用 slug 表回填 <a id> 与 TOC 链接
self-check: 每条 TOC 链接的 slug ∈ 正文标题 slug 集合；否则放弃 TOC（返回原文）
```

- 重复标题：首次保留，后续追加 ` (2)`/` (3)`，slug 同步唯一化。
- 目录块仍用 `## 书签`，条目上限 500，超出截断并提示。
- 入口幂等（§3.0）。

### 3.3 交付门（**只减不加**）

`assemble.delivery_verdict` 四绿 → 三绿：

| 门 | 判据 | 变化 |
|---|---|---|
| ~~epubcheck~~ | — | **删除** |
| 守恒 | 现有 ≥95% | 不变 |
| 结构 | 现有 structure_mode 依据 | 不变 |
| 识别完整 | 现有 pending/error 页判据 | 不变 |

**新增 readiness 指标不进 `delivery_verdict`**——既有契约明确禁止（`core/quality_scan.py:194`「交付判定仍以四绿为准，档位只影响展示」；`pipeline.py:445-447`「不进 delivery_verdict：存量书不因口径变化被自动改判」）。

新增指标只写两处：

- `report["content_quality"]["readiness"]`：脚注定义覆盖率、TOC 死链数、空章比例、超长行数、重复标题数。
- `report["review_reasons"]`：超阈值时追加人话提示（不影响 `overall`）。

`quality_scan.scan_markdown` 扩展输出上述字段，`classify()`/`quality_tier()` 沿用现有 ok/warn/review 分级。

## 4. 数据流与缓存

- `GenerateOptions` 删除 `epub`/`epub_options`/`cover_path`；注意 `pipeline.py:61` 与 `:65` 对 `self.epub_options` 重复赋值、`:63` 的 `structure` 依赖，删除时一并理顺。
- `formats` 由调用方传 `["md"]` 或 `["md","txt"]`。
- `OUTPUT_RULES_VERSION` 7 → 8。**副作用**：583 本缓存全部失效；用户已明确不重出，当前无成本，但日后单本「重输出」会重跑结构 LLM（`generation_budget_sec=300s`/本）——建议 GUI 重输出面板加提示，不静默失效。
- `OutputTarget.generate()`：一次 generate，按 formats 逐格式落盘；`failed_formats` 机制保留。
- `_FORMATS` 保留 legacy `"epub"` 键供迁移/历史展示，但生成入口白名单必须在 `main.py:_parse_formats` 与 GUI 收集处**先拦住**，否则 `cached()` 会拿旧 EPUB 成品产生假命中。

## 5. 回滚

- 全部改动按切片提交（§implement.md S1-S9），任一失败 `git revert` 对应切片。
- 存量成品不动，删功能后随时可通过 revert 恢复生成能力。
- 不涉及 DB schema，无数据迁移回滚风险。
- **验收注意**：`output/` 不受 git 跟踪（`git ls-files output/books` → 0），「存量未改动」必须用 mtime 快照或文件清单哈希验证，不能用 `git status`。

## 6. 风险与缓解

| 风险 | 缓解 |
|---|---|
| 误删共用能力 | §2.2 先迁后删 + 全量 pytest 门 |
| 清洗新规则破坏既有书 | R14-R16 加幂等测试；分阶段验证（§7） |
| 圈码回退误伤 | 只改标记不动文字：全库 583 本比对「除 `[^N]`↔圈码外零差异」 |
| 交付门放宽导致质量不可见 | readiness 指标进报告与 `review_reasons`，不静默 |
| 历史 epub 索引导致 KeyError/假命中 | `_FORMATS` 保留 legacy 键 + 入口白名单拦截 |
| GUI/CLI 残留引用 | `grep -rn epub` 验收项 + 启动冒烟 |
| 回归套件失去 epubcheck 基线 | 用 `quality_scan.classify` severity 分布 + 守恒/结构命中率作新基线 |

## 7. 分阶段验证（隔离删除风险与范式风险）

MD 渲染路径不依赖 EPUB（`render_markdown` 只用 `clean_publish_markdown` + `inject_heading_anchors_and_toc`），因此：

1. **阶段 A（仅删除 EPUB，不动范式）**：抽 3 本不同类型书在临时目录重出，**MD 输出应逐字节一致**。这是删除安全性的最强证明。
2. **阶段 B（范式重构后）**：同样 3 本书，MD 输出按预期改善（圈码回退成印刷体、无长行、TOC 可解析）。

两阶段分开验收，失败时可立即定位是删除侧还是范式侧引入。

## 8. MD 体例重构（面向 agent 消费）

> 需求变更：EPUB 外包给其他 agent 生成精装版，MD 定位改为「人类可读 + agent 可消费」的中间表示。
> 排查依据见 `research/md-format-redesign.md`。

### 8.1 现状问题（实测）

| 问题 | 规模 |
|---|---|
| 目录是 `inject_heading_anchors_and_toc` **事后扫描**正文标题行的派生物，非结构化数据 | 全部 |
| 孤儿锚点（正文有 `<a id>` 但 TOC 无条目） | 39 本 / 1227 个 |
| TOC 显示名 ≠ 正文标题 | 30 本 / 72 处 |
| TOC 标题在正文以普通行出现 | 151 / 231 本 |
| 标题降级丢 `#` 前缀 | `text_utils.py:396-398` `body_lines.append(title)` |
| 无书级元数据、无页码锚点、无稳定 ID | 全部 |

### 8.2 目标结构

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
<!-- toc:end -->

---

<a id="ch-000"></a>
# 前言

<!-- page:12 -->
正文……

[^1]: 脚注内容

![图 2-1-1 呼吸系统解剖](images/abc123.jpg)
```

### 8.3 实现要点

**front matter**（新增 `core/generation/frontmatter.py` 或在 `render.py` 内）：

- 数据源：`title_info`（`pipeline.py:353`）、`metadata`（`metadata.py:55-167`）、`len(page_blocks)`、`len(chapters)`、`OUTPUT_RULES_VERSION`。
- 抽不到的字段写**空字符串**，不写 `null`（避免 agent 解析分歧）。
- YAML 手写序列化（值含 `:`/`"`/换行时加引号），不引入 PyYAML 依赖。

**稳定章节 ID**：

- `ch-{i:03d}`（章）、章内小节 `ch-{i:03d}-{j:03d}`。
- 替代中文 slug：URL 安全、重出稳定、agent 可稳定引用。

**页码锚点**：

- 改 `_slice_md`（`assemble.py:185`）：拼接多页时在每页首行前插 `<!-- page:{pb["page_num"]} -->`（当前页边界已丢失，`page_num` 可取）。
- 体积：每页约 15 字符，407 页书 +6KB（<0.5%）。

**目录生成方式变更（架构改动）**：

- **主 TOC**：由 `assembled["chapters"]`（`title`/`level`/`front_matter`/`start_page`）直接生成，**不再扫描文本**。收益：零孤儿锚点、零显示名不符、零降级标题。
- **章内小节**：正文 `###` 仍需锚点，保留扫描但限定章内，并修掉 §3.0 的 4 个缺陷。
- **自检**：每条 TOC 链接必须有对应 `<a id>`；不通过则不输出 TOC 段（宁缺勿错）。
- **边界注释** `toc:begin`/`toc:end` + 显式序号：agent 可整体提取或替换，不靠解析缩进。

**语义元素约定（agent → EPUB3 映射）**：

| Markdown | EPUB3 |
|---|---|
| `#`/`##`/`###` | `<h1>`/`<h2>`/`<h3>` + nav 层级 |
| `[^N]` + 章末 `[^N]:` | `epub:type="noteref"` + `<aside epub:type="footnote">` |
| `![alt](images/x.jpg)` | `<img>` + manifest；**alt 必须非空** |
| 管道表格 + 表题行 | `<table>` + `<caption>` |
| `> 引用` | `<blockquote>` |
| `$...$`/`$$...$$` | MathML |
| `<!-- page:N -->` | page-list / 校对定位（渲染忽略） |

**派生格式适配**：

- `strip_markdown` 必须跳过 front matter 与 HTML 注释，否则 TXT 出现 YAML 噪声。
- `core/pdf_generator.py` 的书签改为从结构化 chapters 取，不再扫文本。

### 8.4 风险

| 风险 | 缓解 |
|---|---|
| 目录生成从扫描改为结构化，属架构改动 | 独立切片 + 全量回归 + 3 本样书人工核对 |
| front matter 破坏 Markdown 渲染 | YAML 语法严格自测；旧成品不受影响 |
| 页码锚点污染正文阅读 | HTML 注释在渲染时不可见；TXT 侧必须剥离 |
| `strip_markdown` 漏改导致 TXT 噪声 | 加单测断言 TXT 首行不是 `---` |
| 章节 ID 变更破坏既有引用 | 旧成品不重出；新书首次生成即用新 ID |
