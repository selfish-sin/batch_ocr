# 诊断查证证据（2026-12-07）

## 目的

对上一轮 EPUB 质量诊断逐条做实证复核，纠正错误前提，为 prd/design 提供事实基础。
所有命令只读；未改任何成品文件。

## 目标文件与基线

- EPUB：`output/books/epub/无身体的器官：论德勒兹及其推论.epub`
- MD：`output/books/markdown/无身体的器官：论德勒兹及其推论.md`（238,210 字符，4 处污染）
- TXT：`output/books/txt/无身体的器官：论德勒兹及其推论.txt`（4 处污染）
- DB：`output/batch_ocr.db`，file_id=2846，filename=`无身体的器官：论德勒兹及其推论.pdf`，407 页，status=done
- 源 PDF：`C:\Users\21886\Downloads\无身体的器官：论德勒兹及其推论.pdf`（存在，407 页）

## EPUB 结构（诊断属实）

- ZIP 首项 `mimetype` 且 compress_type=0（STORED）：EPUB3 外壳合规。
- manifest 28 项 / spine 24 项 / nav 26 链接；chapter-0 ~ chapter-23 共 24 个 XHTML。
- 图片：`OEBPS/Images/cover.jpg` + 1 张插图 `105aadae...jpg`，引用正常。
- 正文总计 233,002 字符（逐章去标签统计）。

## P0 污染：诊断属实，但根因判断被纠正

### 污染分布（EPUB）

| 章 | 标题 | 字符数 | 污染段 |
|---|---|---:|---:|
| ch1 | 导论：相遇，而非对话 | 4,240 | 1 |
| ch2 | 德勒兹 | 476 | 1 |
| ch18 | 象征中的真实 | 7,310 | 1 |
| ch19 | 推论 | 524 | 1 |

4 段均为同一段英文：`The Ground Truth image displays a single, solid horizontal line... Rule 2 (UNDERSCORE & LINE RULES)...`

### DB 层证据（决定性）

`pages` 表该 file_id 第 37/39/223/225 页，`ocr_text` 与 `ocr_md_text` 内容**就是**这段英文，ocr_engine=`mineru`，ocr_status=done，长度 558/560/655/619，**无中文正文**。

全库扫描：78 页 / 32 个 file_id 的 `ocr_text` 或 `ocr_md_text` 含该特征串，引擎**全部**是 `mineru`。属系统性幻觉，不是个例。

### 源页渲染（推翻"原文丢失"前提）

用 PyMuPDF 渲染源 PDF 第 37/39/223/225 页（110 dpi，610×971），PIL 灰度像素统计：

| 页 | 非白像素(<245) | 占比 | 深色像素(<200) |
|---|---:|---:|---:|
| 37 | 6 | 0.001% | 0 |
| 39 | 0 | 0.000% | 0 |
| 223 | 25 | 0.004% | 0 |
| 225 | 3 | 0.001% | 0 |

PDF 内嵌文本长度均为 0。结论：**这 4 页是纯空白页，原文从未存在**。MinerU 对空白页产生了推理残留幻觉。修复 = 置空/删除，零 OCR 额度；上一轮"回源重 OCR"的建议不成立（重跑只会再得到空白）。

## P1 章节切分（诊断属实）

ch20「1. 科学：弗洛伊德与认知主义」36,459 字 / ch21「2. 艺术：传声头像」34,140 / ch22「3. 政治：祈求文化革命」29,899，合计 100,498 ≈ 全书 43.1%。

内部独立成段的小节标题候选（已从 MD 与 XHTML 双读出）：

- ch20：`“自创生系统”`、`模因，无处不在的模因`、`反对连接伦理学`、`“愉悦的轻微震惊”`
- ch21：`镜头之眼`、`希区柯克：反对柏拉图`、`剪辑的目光`、`幻想崩塌之时`、`“我，真理，在言说”`、`超乎道德`
- ch22：`对德勒兹的雅皮式解读`、`微观法西斯主义`、`因特网政治`、`反对帝国`、`论革命的永恒现实性`

排除项（正文断句/脚注/索引，非标题）：`仍然必须做出决定)?`、`“生命事实”。①`、`教的逻辑提供了关键点。①`、`不同于交流的事情。”①`、`“‘你就这样沉默不语吗，天堂的沙皇？’”`、`索引` 及其条目。

## P1 脚注（诊断属实，补充分型）

- 全书圈码字符 545 个；段首圈码注释块 264 段（MD 段落切分统计），正文内嵌引用标记 212 段。
- `noteref` / `<aside` 在 EPUB 中均为 0。
- CIP 页（chapter-0）的 `I. ①无… II. ①斯… III. ①德勒兹… IV. ①B565.59` 是分类序号，不是脚注——结构化时必须排除，否则误标。
- 注释块样例：`① 尼采（Friedrich Wilhelm Nietzsche，1844—1900）：德国著名哲学家…`、`① 马力奥·邦格《因果律与现代科学》…`

## P2 / P3（诊断属实）

- OPF `dc:*`：identifier/title/language/publisher/date/rights 均有，**无 `dc:creator`/`dc:contributor`**。版权原文在 chapter-0：`[斯洛文尼亚] 斯拉沃热·齐泽克 著 吴静 译`。
- nav landmarks：`<a epub:type="frontmatter" href="Text/chapter-0.xhtml">封面</a>`，但 chapter-0 是前言+版权页，语义错位。
- chapter-0 `<body class="copyright">` 套整章，前言被压成版权页样式。
- main.css 命中：复方块 1 / 原文三段式 1 / 证型 1 / `.formula` 1 / `.f-comp` 1 / `blockquote.yw` 4——中药学模板残留。

## 工具可用性（纠正"EPUBCheck 没装"）

- `tools/epubcheck/epubcheck-5.3.0/epubcheck.jar` 存在（配套 lib/*.jar 齐全）。
- `java -version` → Java 17.0.14 LTS。
- 结论：可做 epubcheck 实测硬验收，0 错 0 警可作为验收门。

## 未提交改动（与本任务无关，勿混入 commit）

- `git status`：` M model_cards.json`（新增一张 deepseek-flash 结构层卡，`api_key` 空串 + `api_key_env=STRUCT_LLM_KEY_DEFAULT`，扫描无明文 Key），`?? .arts/`（仅 `settings.json`，编辑器 diff 视图配置）。
- 处理：保留原样，不 add、不提交、不修改。
