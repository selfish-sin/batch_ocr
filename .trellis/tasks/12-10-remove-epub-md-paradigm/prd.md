# 删除 EPUB 生成并重构 MD 生成范式与体例

## Goal

删除 EPUB 生成能力，把文档生成链路收敛为 **MD（唯一结构源）+ TXT（MD 派生）**。

**MD 的新定位**：不再只是最终阅读产物，而是 **「人类可读 + agent 可消费」的中间表示**——因为 EPUB 将外包给其他 agent 生成精装版，本项目产出的 MD 必须让外部 agent 能可靠地：

1. 读到完整书级元数据（不必从正文猜）；
2. 精确定位章节边界与层级（不必解析缩进）；
3. 追溯页码（做 page-list 导航与校对）；
4. 直接映射 EPUB3 语义元素（脚注 / 图片 / 表格 / 公式）。

同时修复 2026-12-10 全量实证出的质量缺陷。**不重出存量成品。**

## Background

- 三轮只读调研证据：
  - `research/epub-touchpoints.md`（EPUB 全量触点）
  - `research/md-quality-evidence.md`（583 份真实 MD 扫描 + DB 归因）
  - `research/md-format-redesign.md`（**目录来源排查 + 新体例设计**）
  - `research/review-corrections.md`（代码级复查纠错）
- 关键结论：
  - EPUB 是一条纵切线，不是独立开关。
  - 当前目录（`## 书签`）是 `inject_heading_anchors_and_toc` **事后扫描正文标题行**的派生物，不是结构化数据——实测 39 本 1227 个孤儿锚点、30 本 72 处显示名不符、151/231 本有 TOC 标题在正文以普通行出现、且不幂等。
  - MD 侧质量缺陷的共同根因是"清洗出口只删不补、目录无结构语义、质量门不看成品"。

## Requirements

### R1 删除 EPUB 生成能力

- 移除 `core/epub_generator.py`、`core/epub_validator.py`、`core/generation/cover.py`、`core/generation/render.py::pack_epub`。
- 移除 CLI/GUI/脚本的 EPUB 选项与分支：`main.py --formats` 白名单、`gui.py` 三处勾选框与 `HAS_EPUB_LIB`、`scripts/reoutput_books.py` 默认格式、`scripts/regress_v2.py` 的 epubcheck 阈值。
- 移除打包资产与依赖：`tools/epubcheck/`、`build.spec` 资源、`requirements.txt` 的 `markdown`/`latex2mathml`、封面字体打包。
- 移除 `.env.example`/`config.yaml` 的 AI 封面配置项。

### R2 保留共用能力（先迁移，后删除）

以下三处"伪 EPUB 符号"必须先迁移到非 EPUB 模块，再删源文件：

- `_is_back_matter` / `_BACK_MATTER_RE` → `core/generation/assemble.py`（消费者 `assemble.py:16,254`）。
- `split_title_author` → `core/generation/title.py`（消费者 `title.py:144`）。
- `EpubOptions.structure` 默认值 `"llm"` → 内联为 `GenerateOptions.structure` 默认（消费者 `pipeline.py:63`）。

### R3 MD 清洗规则补齐（R14-R16）

- **前置：修 TOC 注入 4 个既有缺陷**（与删 EPUB 无关，独立切片）：不幂等、标题降级丢 `#`、去重丢条目、显示名被改写。
- **R14 圈码回退（设计已改，2026-12-10 实测后定稿）**：`$\textcircled{N}$` 经 R6 转成 `[^N]` 后，**没有 `[^N]:` 定义的一律回退成印刷体圈码**（`①`/`㉑`/`（40）`）。原方案（迁移 `_extract_inline_footnotes` 抽行内定义为章末脚注 + 行首裸圈码转 `[^N]`）经实测否决：存量 583 本共 65443 处 `[^N]`、**0 条定义行**，引用后的文本 99.99% 是正文续句（首字 Top5 = `，/这/在/的/因`），抽成定义等于把正文搬走；行首裸圈码 31194 行绝大多数是【词解】词条/参考书目/列表项，转成脚注会把可见段落藏到章末，且编号逐条重启会撞 ID。回退方案零文字搬动、与纸书一致。
- **R15 页眉页脚识别**：只删「间隔均匀」的重复行（中位间隔 ≥20 行 + MAD/中位 ≤0.15），保留首次出现；装饰页码 `· 207 ·` 与行内连排页码 `·201·201·…` 直删。**不按频次删**——实测高频重复行全是教材小节标题（`【诊断】`55 次）、答案键（`答案：C。`658 次）、词典小节名（`Anmerkungen.`6132 次）。
- **R16 超长行重排**：只处理 >2000 字、含句末标点、非表格/公式/结构行，按句号切句后累积到 ≥300 字落段。阈值不用 500：500-2000 区间 27918 行是学术书正常长段落。
- **结构层补 level 3**：让小节规则产出 `###`，减少空壳章与巨型章。
- **交付门只减不加**：`delivery_verdict` 四绿改三绿（去 epubcheck）。新增 readiness 指标**不进交付判定**（既有契约禁止），只进 `report["content_quality"]` 与 `review_reasons` 提示。

### R7 MD 体例重构（面向 agent 消费，核心）

详细设计见 `research/md-format-redesign.md`。

- **YAML front matter**：书级元数据显式化（`title`/`author`/`contributor`/`publisher`/`year`/`isbn`/`language`/`pages`/`chapters`/`generator`/`rules_version`）。抽不到的字段写空字符串，不写 `null`。
- **稳定章节 ID**：`ch-{序号:03d}` 替代中文 slug（URL 安全、重出稳定）。
- **页码锚点** `<!-- page:N -->`：`_slice_md` 拼接多页时插入，保留页边界（当前已丢失）。
- **目录由结构化 chapters 生成**，不再事后扫描正文标题：零孤儿锚点、零显示名不符、零降级标题。
- **TOC 边界注释** `<!-- toc:begin -->` / `<!-- toc:end -->` + 显式序号，便于 agent 整体提取或替换。
- **TOC 自检**：每条链接必须有对应 `<a id>`，不通过则不输出 TOC 段。
- **章内小节**仍走扫描，但限定章内且修掉 R3 前置的 4 个缺陷。
- **语义元素约定**：脚注 `[^N]` + 章末定义、图片 alt 必须非空、表格带表题行、公式 `$...$`/`$$...$$`。
- **TXT 派生**：`strip_markdown` 必须跳过 front matter 与 HTML 注释。

### R4 不重出存量

- 583 份既有 MD、491 份 EPUB、484 份 TXT **保持原样**，本任务不批量重跑、不删除、不去重。
- 33 组重复书留待独立任务处理。

### R5 版本与缓存契约

- 改清洗/TOC/体例规则必须 `OUTPUT_RULES_VERSION` +1（进入指纹），否则用户主动重输出会被误判"已跳过"。
- 历史 `formats.epub` 索引与 `output/books/epub/` 目录保留只读兼容，不因删功能而清理。

### R6 文档同步

- README、CONTEXT.md、`docs/CONTEXT_PITFALLS.md`、`docs/RESTORE.md`、`.trellis/spec/backend/runtime-regression-contracts.md` 中 EPUB 口径同步收敛为 MD/TXT。
- 新增 MD 体例规范文档：固定 R1-R16 顺序、幂等约束、front matter 字段契约、agent 映射表。

## Out of Scope

- 存量成品重出/清理/去重。
- 历史 EPUB 成品的删除或迁移。
- 新增 EPUB 之外的输出格式。

## Constraints

- 单人自用本地工具，不引入产品化能力。
- 常量/配置单点定义；不重复实现已有清洗规则。
- 一个逻辑单元一个 commit，不攒批。
- 风险等级：**M2**（跨模块、多切片、需全量回归；不涉数据库 schema 变更）。

## Acceptance Criteria

### 删除侧

- [ ] `grep -rn "epub" core/ main.py gui.py scripts/` 仅剩历史只读兼容点（`_FORMATS` legacy、迁移函数、注释），无生成路径。
- [ ] `--formats` 只接受 `md,txt`；GUI 不再出现 EPUB 勾选框。
- [ ] **阶段 A 验证**：仅删除 EPUB（不动体例）后，抽 3 本书重出到临时目录，**MD 输出与删除前逐字节一致**。
- [ ] 存量 583 份 MD 未被修改（**用 mtime 快照或文件清单哈希验证，`output/` 不受 git 跟踪**）。

### 体例侧（agent 可消费性）

- [ ] 新 MD 首行是合法 YAML front matter，字段齐备（抽不到的写空字符串，不写 `null`）。
- [ ] 主 TOC 由 chapters 结构化生成：TOC 条目数 == 正文 `<a id="ch-...">` 数，**孤儿锚点 = 0、显示名不符 = 0**。
- [ ] 每条 TOC 链接都能在正文找到对应 `<a id>`；自检不通过时不输出 TOC 段。
- [ ] 页码锚点 `<!-- page:N -->` 存在且 N 覆盖全书实际页范围。
- [ ] 章节 ID 形如 `ch-000`/`ch-001`，稳定且唯一。
- [ ] TXT 派生不含 front matter 与 HTML 注释噪声。

### 质量侧

- [ ] **阶段 B 验证**：3 本书（教材/学术/扫描件各一）MD 满足：脚注引用 100% 有定义、无重复页眉页脚、无 500+ 字符黏连行、图片 alt 非空。
- [ ] `inject_heading_anchors_and_toc`（章内小节）二次调用幂等；标题降级不再丢 `#`。
- [ ] `delivery_verdict` 只剩三绿（无 epubcheck）；readiness 指标出现在 `report["content_quality"]` 且不影响 `overall`。
- [ ] `OUTPUT_RULES_VERSION` 已 +1，且 GUI 重输出面板有缓存失效提示。

### 阅读价值侧（2026-12-10 用户新增硬约束）

> 用户原话："MD 它本身也有阅读价值，也要保证一定的阅读价值啊，并不是完全就是为了人家。"

- [ ] 标准 Markdown 渲染器打开时，**机器标记不干扰阅读**：front matter 折叠/渲染为属性表；`<!-- page:N -->` 与 `toc:begin/end` 不可见；`<a id>` 不产生可见文本。
- [ ] 目录保持人类可读的有序列表（不是代码块/JSON）。
- [ ] 正文段落、标题、脚注、图片说明在渲染后连续可读，不出现空段、断行、标记泄漏。
- [ ] 页码锚点密度受控：每页最多 1 个，且仅在页边界插入，不打断段落。

### 工程侧

- [ ] 全量 `pytest` 通过（允许删除 EPUB 专属用例，不允许跳过/放宽 MD/TXT 用例）。
- [ ] `scripts/regress_v2.py` 有替代 epubcheck 的新回归基线。
- [ ] 新增 MD 体例规范文档（含 front matter 字段契约 + agent 映射表）。
- [ ] CONTEXT.md / README / spec 已回写。

## Open Decisions（未获明确答复，按推荐默认执行，评审时可推翻）

| # | 决策 | 默认值 |
|---|---|---|
| D1 | 491 本存量 EPUB | 保留只读，不删不移 |
| D2 | 封面功能 | 一并下线（含 AI 封面开关与字体） |
| D3 | TXT | 保留，作为 MD 派生格式 |
| D4 | 交付门 | 三绿；readiness 只进报告不判死（遵守既有契约） |
| D5 | 等级 | M2 |
| D6 | 页码锚点 | **开启**（体积 +<0.5%，agent 做 page-list 必需） |
| D7 | 目录标题 | `## 书签` → `## 目录` + 边界注释（旧成品不受影响） |
| D8 | front matter 格式 | YAML（agent 友好、GitHub 渲染兼容） |

> **2026-12-10 用户确认**：以上 D1-D8 全部按推荐默认值执行；额外强调 MD 的阅读价值（见「阅读价值侧」验收项）。

## Notes

- 本任务创建于 2026-12-10；用户明确"不用重出"。
- **2026-12-10 需求变更**：EPUB 外包给其他 agent 生成精装版，MD 定位改为"人类可读 + agent 可消费"的中间表示，新增 R7 体例重构。
- 规划工件：`design.md`（技术设计）、`implement.md`（执行清单）。
- 调研证据：`research/md-format-redesign.md`（目录排查 + 体例设计）、`research/review-corrections.md`（复查纠错）。
