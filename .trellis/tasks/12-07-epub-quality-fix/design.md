# 技术设计：单本 EPUB 成品修复

## 边界与总体策略

**一次性成品修复，不改通用出书管线。** 理由：

- 用户范围 = 只修这一本（`output/books/epub/无身体的器官：论德勒兹及其推论.epub`）。
- 通用管线（`core/generation/pipeline.py`）改结构层会触发 `OUTPUT_RULES_VERSION`、影响全库重输出，还可能重新调用 LLM（花钱、结果不确定）——与"零额度、只修一本"相悖。
- 直接在成品 EPUB 解包目录上做定点修复，再重新打包，是改动面最小、可回滚、可 epubcheck 验收的路径。

## 数据流

```
原 EPUB ──解包──> staging 目录
                   ├─ OEBPS/Text/chapter-{1,2,18,19}.xhtml  删 4 段英文推理残留
                   ├─ OEBPS/Text/chapter-{20,21,22}.xhtml   按小节标题拆成多个 chapter-N.xhtml
                   ├─ 全部 chapter-*.xhtml                   圈码注释块 ↔ noteref/aside 结构化
                   ├─ OEBPS/Text/chapter-0.xhtml             拆版权页/CIP 与前言
                   ├─ OEBPS/content.opf                      +dc:creator/dc:contributor；manifest/spine 增补
                   ├─ OEBPS/nav.xhtml                        目录同步；landmarks 语义修正
                   └─ OEBPS/Styles/main.css                  删中药学模板规则
              ──重打包──> 新 EPUB（epubcheck 验收）──通过后替换原文件（原文件先归档）

同源文本：
  output/books/markdown/{name}.md  ──删 4 段污染 + 加小节标题 + 脚注标记──> 覆盖（先归档）
  output/books/txt/{name}.txt      ──删 4 段污染──> 覆盖（先归档）
  DB pages(file_id=2846, page 37/39/223/225) ocr_text/ocr_md_text ──置空──> 备份库后写
```

## 关键约定

### 1. 污染清理判据

只匹配完整特征串 `The Ground Truth image displays a single, solid horizontal line` 所在的**整段 `<p>`**，不做模糊删除。MD/TXT 按同一特征串删整行段落。DB 置空前核对 4 页原文即该特征串（无中文正文），避免误删。

### 2. 章节重切判据（人工确认过的候选）

- ch20「1. 科学」：`“自创生系统”`、`模因，无处不在的模因`、`反对连接伦理学`、`“愉悦的轻微震惊”`
- ch21「2. 艺术」：`镜头之眼`、`希区柯克：反对柏拉图`、`剪辑的目光`、`幻想崩塌之时`、`“我，真理，在言说”`、`超乎道德`
- ch22「3. 政治」：`对德勒兹的雅皮式解读`、`微观法西斯主义`、`因特网政治`、`反对帝国`、`论革命的永恒现实性`

**排除**：`仍然必须做出决定)?`、`“生命事实”。①`、`教的逻辑提供了关键点。①`、`不同于交流的事情。”①`、`“‘你就这样沉默不语吗，天堂的沙皇？’”`、`索引` 及其后索引条目——均为正文断句/脚注/索引，不是节标题。

切法：在 XHTML 中把该 `<p>` 提升为 `<h2>` 并在此处断开成新 `chapter-N.xhtml`；每个新文件有独立 `<h1>`（原标题）+ `<h2>`（小节名）结构或按现有章样式统一。OPF manifest/spine 按新文件顺序全量重建，nav 目录同步。**章编号重排**后所有链接、锚点一并更新。

### 3. 脚注结构化判据

- 识别：段落以 `①②③④⑤⑥⑦⑧⑨⑩` 开头且后接空格或中文/西文注释内容 → 注释块。
- 排除：CIP 段（`I. ①无… II. ①斯… III. ①德勒兹… IV. ①B565.59`，在 chapter-0 版权页）与正文句中圈码（"尼采①在1874年"——这是引用标记，保留为 `noteref`）。
- 转换：
  - 注释块 `<p>① 注释内容</p>` → `<aside id="fn-{章}-{seq}" epub:type="footnote"><p>注释内容</p></aside>`
  - 正文引用圈码 → `<a epub:type="noteref" href="#fn-{章}-{seq}">①</a>`
- 配对：以章为单位，圈码数字 → 该章内同号注释块（按出现顺序配对，支持同章多次引用指向同一注）。无法配对的引用标记保守保留原样，不制造空链接。
- 抽样验收：每章抽 2 条，共 ≥10 条，核对注释内容与引用位置语义一致。

### 4. ch0 拆分

chapter-0.xhtml 现含：版权页/CIP（英文版权行、ISBN 等）+ 前言正文，`body class="copyright"` 套住全章。拆为：
- `chapter-0a.xhtml`（版权页/CIP，`body class="copyright"`）
- `chapter-0b.xhtml`（前言，`body class="frontmatter"` 或普通正文样式）

nav 的 `frontmatter` landmark 指向 0a（封面/版权语义），目录"前言"指向 0b。

### 5. 元数据

OPF 的 `<dc:creator>` 取 ch0 原文 `[斯洛文尼亚] 斯拉沃热·齐泽克 著` → `斯拉沃热·齐泽克`；`<dc:contributor>吴静</dc:contributor>` 取 `吴静 译`。不补 `dc:date`/`dc:publisher`（已有且不属本次范围）。

### 6. CSS

删 main.css 中：注释「复方块」「原文三段式」「1. 证型」及 `.formula`/`.f-comp`/`blockquote.yw` 相关规则。保留正文/标题/脚注/图片等本书实际使用的样式。

## 回滚与验收

- 备份目录：`output/_custom/archive_epub_fix_<stamp>/`，含原 EPUB/MD/TXT + `output/batch_ocr.db` 副本 + MANIFEST（路径、SHA-256、时间）。
- 验收顺序：字数守恒 → XML well-formed → epubcheck（jar + Java 17）→ 链接完整性复检 → 4 段污染零命中 → 抽样脚注/目录 → commit。
- 任何一步失败：从备份恢复原文件，标 `[WIP-FAIL]` 提交，不静默半完成。
