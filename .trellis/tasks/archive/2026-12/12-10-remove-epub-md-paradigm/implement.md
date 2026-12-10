# 执行计划：删 EPUB + MD 范式与体例重构

> 前置：S0 评审通过后 `task.py start`。每片一个 commit，验证不通过不进入下一片。
> 全程不重出存量（用户 2026-12-10 明确）。
> **本文件已按 `research/review-corrections.md` 与 `research/md-format-redesign.md` 重排**（S1-S10）。
> **2026-12-10 需求变更**：EPUB 外包给其他 agent，MD 定位改为「人类可读 + agent 可消费」的中间表示，新增 S9 体例重构。

## S0 规划评审（本文件所在阶段）

- [ ] 用户评审 `prd.md` / `design.md` / 本文件；确认 D1-D8 默认值。
- [ ] `python ./.trellis/scripts/task.py start 12-10-remove-epub-md-paradigm`
- 验证：`task.py current --source` 指向本任务，status=in_progress。

## S1 修 TOC 注入 4 个既有缺陷（独立切片）

> 与删 EPUB 无关，先修是因为 S9 体例改造会放大它。四个缺陷见 `research/md-format-redesign.md` §二。

- [ ] **不幂等**：`_TOC_HEADER_RE`（`core/text_utils.py:196`）增加「书签」；或函数入口检测已存在 `## 书签` 块则直接返回。
- [ ] **标题降级丢 `#`**：`text_utils.py:396-398` 的 `body_lines.append(title)` 改为保留原 `line`（含 `#` 前缀）。
- [ ] **去重丢条目**：`seen_norms` 命中时不再静默丢弃，改为后续同名标题加序号并生成独立锚点。
- [ ] **显示名被改写**：去掉 `if len(title) > len(first["title"]): first["title"] = title` 的升级逻辑，TOC 显示名必须与锚点处标题一致。
- [ ] 加幂等断言到 `tests/test_publish_clean.py`。

验证：
```bash
python -m pytest tests/test_publish_clean.py -q
python -c "from core.text_utils import inject_heading_anchors_and_toc as f; a,_=f('## A\n\nx\n'); b,_=f(a); print('IDEMPOTENT:', a.strip()==b.strip())"
```
回滚点：本片单独 commit。

## S2 迁移伪 EPUB 符号（零行为变更）

- [ ] `_is_back_matter`/`_BACK_MATTER_RE` 迁到 `core/generation/assemble.py`。
- [ ] `split_title_author` 迁到 `core/generation/title.py`。
- [ ] `GenerateOptions.structure` 默认值内联 `"llm"`；理顺 `pipeline.py:61/63/65` 的 `epub_options` 重复赋值与依赖。
- [ ] `epub_generator.py` 从这两处消费者中解耦（可临时 re-export 保持兼容）。

验证：
```bash
python -m pytest tests/generation/test_assemble.py tests/generation/test_title.py -q
python -m pytest -q -x
```
回滚点：本片单独 commit。

## S3 圈码：R14 无定义引用回退（原 R14+R17 方案实测否决，见 design §3.1）

- [x] **R14**：`revert_undefined_footnote_refs()` 落在 `core/text_utils.py`——有 `[^N]:` 定义保留，无定义回退成印刷体圈码（`①`/`㉑`/`（40）`）。
- [x] 位置两处：R8 之后（赶在 R9 伪链接前）、公式还原后补跑（`[^1]` 的 `^1` 会被裸公式定界当上标隔离）。
- [x] 不迁 `_extract_inline_footnotes`、不做行首裸圈码转脚注（实测：65443 处引用 0 条定义，引用后是正文续句；行首圈码是【词解】/参考书目等可见正文）。
- [x] 补用例：CIP `I. $\textcircled{1}$内…` → `I. ①内…`、参考书目 `[^7]，第211页` → `⑦`、【词解】行原位保留、有定义保留、`（40）` 兜底、公式内引用补跑、幂等。
- [x] 全库 583 本验证：回退后 0 处残留 `[^N]`；除标记外正文零差异（归一化比对）。
- [x] 既有断言同步：`test_epub_generator.py` 的 `[^1]`/`[^2]` 断言改为 `①`/`②`。

验证：
```bash
python -m pytest tests/test_publish_clean.py tests/test_output_readability.py -q
python -m pytest -q -x
```
回滚点：本片单独 commit。

## S4 页眉页脚（R15）+ 超长行（R16）

- [x] **R15**：`strip_repeated_page_headers()` —— 4-40 字非结构行、> max(20, 行数×0.5%)、中位间隔 ≥20、cv ≤0.15 → 删第 2 次起；装饰页码与行内连排页码直删。
- [x] **R16**：`reflow_long_paragraphs()` —— >2000 字、非表格/公式/结构、含句末标点 → 切句累积到 ≥300 字落段；单句 >2000 再按分号细分。
- [x] 阈值实测：`Anmerkungen.` 6132 次是词典小节名不是页眉（初稿判错）；500-2000 字长行 27918 行是正常段落（阈值改 2000）。
- [x] 补用例：均匀页眉删至 1 次、答案键/短间隔标签/结构标题保留、装饰页码、行内页码串、短文档不动、超长行切分、表格/公式/英文段不动、幂等。
- [x] 全库实测：R15 删 6235 行 / 34 本（全是书名/刊头/水印/页码），R16 增 1322 行 / 25 本，零非幂等。

验证：
```bash
python -m pytest tests/test_publish_clean.py -q
python -m pytest -q -x
```
回滚点：本片单独 commit。

## S5 结构层 level 3

> 原「TOC 两遍」已并入 S1（修缺陷）与 S9（结构化生成），本片只做结构层。

- [x] 结构层小节规则产出 `###`：`assemble._promote_sections` 已存在（2026-12-08），`render_markdown` 已按 `level` 映射 `#/##/###`——本片核实无需改动。
- [x] 目录条目上限 500 + 截断提示：`_TOC_MAX_ITEMS`，超出只截列表、正文锚点照旧全加；幂等闸门 `_TOC_BLOCK_RE` 同步允许提示行。
- [x] 实测：存量 32 本目录 >500 条（金融学 1644、岳美中全集中 1534），目录比正文还长。
- [ ] 遗留（转 S9）：金融学有 1628 个 level-2 标题，是章内 `##` 被当章切导致的碎片章，TOC 截断只是止血，S9 由结构化 chapters 生成目录时一并解决。

验证：
```bash
python -m pytest tests/generation/test_structure_visibility.py tests/test_publish_clean.py -q
python -m pytest -q -x
```
回滚点：本片单独 commit。

## S6 交付门三绿 + readiness 指标（只进报告）

- [x] `assemble.delivery_verdict` 四绿 → 三绿（删 `epub_ok` 与 `quality["gates"]["epubcheck"]`）。
- [x] `quality_scan.scan_readiness`：目录死链、重复标题、空节、超长行、脚注引用、圈码数。
- [x] 指标写入 `report["content_quality"]["readiness"]`；`readiness_warnings()` 追加 `review_reasons` 提示。
- [x] **不接进 `overall`**（遵守既有契约）：`delivery_verdict` 只看守恒/结构/识别。
- [x] 重复标题只计数不提示——存量 95406 个标题里 26672 个同名，集中在中医教材的【词解】按条重复，提示会全库刷屏。
- [x] `OUTPUT_RULES_VERSION` 7 → 8；GUI `rerun_plan` 的「只重出成品」文案带上规则版本号。
- [x] 同步 `CONTEXT.md` 交付线描述与 `gui.py` 档位注释里的「四绿」。

验证：
```bash
python -m pytest tests/generation/test_assemble.py tests/test_output_identity.py -q
python -m pytest -q -x
```
回滚点：本片单独 commit。

## S7 删除 EPUB 生成侧 + **阶段 A 验证**（与 S8 合并为一个 commit `82780ef`）

> 合并原因：`main.py`/`gui.py` 在导入期与运行期直接引用被删符号，只做核心侧会让全量测试
> 连收集都失败（`GenerateOptions(epub=...)` / `HAS_EPUB_LIB`）。两片作为「删除 EPUB
> 能力」一个逻辑单元提交，阶段 A 验证在合并后的代码上执行。

- [x] `core/generation/render.py` 删 `pack_epub` 与 EPUB import。
- [x] `core/generation/pipeline.py` 删 `epub`/`epub_options`/`cover_path`/`_resolve_cover`/`pack_epub` 调用/`report["epubcheck"]`/`report["cover"]`/`stages["render"]["epubcheck"]`/返回值 `"epub"` 键。
- [x] 删 `core/epub_generator.py`、`core/epub_validator.py`、`core/generation/cover.py`。
- [x] `core/output_identity.py`：`generate()` 删 `fmt=="epub"` 字节分支；`_FORMATS` 保留 legacy 键。
- [x] `core/output_manager.py` 的 `GenerateOptions(epub=False)` 参数清理。

**阶段 A 验证（删除安全性，最关键）**：
```bash
# 删除前后各抽 3 本书重出到临时目录，MD 应逐字节一致
python -m pytest -q -x
grep -rn "pack_epub\|validate_epub\|EpubOptions\|epub_generator" core/ main.py gui.py scripts/
```
**实测结果（2026-12-10）**：三本（教材 361 页 / 辞典 785K 字 / 扫描件）删除后
MD 298954 / 785504 / 189673 字符，sha256 与删除前基线（`output/_phase_a_before_1.json`，
两次跑一致）逐字节相同；TXT 同。全量 1313 passed。grep 只剩 3 处历史注释。
回滚点：本片单独 commit `82780ef`。

## S8 删除外围：CLI / GUI / 脚本 / 依赖 / 打包

- [x] `main.py`：死导入、`--formats` 白名单改 `md/txt`、epub 分支与返回键、help、labels、汇总打印。
- [x] `gui.py`：12 处触点（`HAS_EPUB_LIB`、三处勾选框、封面开关、复核文案、依赖缺失跳过、产出判定）；历史路径映射保留。
- [x] `scripts/`：`reoutput_books.py` 默认格式、`regress_v2.py` 阈值与 `EpubOptions`、`health_report.py` 体检项、`package_release.py` 资源、`verify.ps1` markdown 检查、`latex_delim_backfill.py` 提示。
- [x] **回归基线**：`regress_v2.py` 用 `quality_scan.classify` severity 分布 + 守恒/结构命中率替代 epubcheck 阈值（tier 只统计不设硬线，避免编造未实测门槛）。
- [x] `requirements.txt` 删 `markdown`/`latex2mathml`；`build.spec` 删 epubcheck/字体/markdown hiddenimports。
- [x] `.env.example`/`config.yaml` 删 AI 封面项。
- [ ] `tools/epubcheck`：只有 `下载.sh` 在 git，jar 不在——按 `cleanup-policy.md` 判定，不走 `git rm`。**未动**：目录保留在原地，不删（保护区/未跟踪 jar）。

验证：
```bash
python -m pytest -q -x
grep -rn "epub\|latex2mathml" core/ main.py gui.py scripts/ requirements.txt build.spec
python main.py --help
```
**实测**：1313 passed；grep 仅剩历史注释与 `_FORMATS` legacy 键；`--formats` help 为 `md/txt`。
回滚点：本片单独 commit `82780ef`。

## S9 MD 体例重构（核心，agent 可消费）

> 依据 `research/md-format-redesign.md`。放在删除之后，因为阶段 A 验证要求"仅删除时 MD 逐字节一致"。

- [x] **front matter**：`render.render_front_matter`，数据源 `title_info` / `metadata` / `len(page_blocks)` / `len(chapters)` / `OUTPUT_RULES_VERSION`；抽不到写**空字符串**不写 `null`；YAML 手写序列化（`\` `"` 换行转义），不引入 PyYAML。
- [x] **稳定章节 ID**：`ch-{i:03d}` / 章内 `ch-{i:03d}-{j:03d}`，替代中文 slug（`heading_slug` 删除）。
- [x] **页码锚点**：`assemble._with_page_marker` 在每页首行前插 `<!-- page:{page_num} -->`；`_content_chars`/`_PAGE_MARKER_RE` 把锚点字符剔除出守恒口径。
- [x] **主 TOC 改为结构化生成**：由 `assembled["chapters"]` 直接生成，**不再扫描文本**；标题 `## 目录`；`<!-- toc:begin -->`/`<!-- toc:end -->` 边界注释 + 显式序号 + 4 空格缩进。
- [x] **章内小节**：`anchor_chapter_sections(md, chapter_id)` 只扫章内，同名不去重（ID 天然唯一）。
- [x] **TOC 自检**：`_toc_self_check` 每条链接必须有对应 `<a id>`，不通过则整段目录不输出（只留空边界注释）。
- [ ] **语义约定（未做，转契约）**：图片 alt 非空 / 表格表题行 / 脚注 `[^N]` + 章末定义 —— 前两项现状由源数据决定（alt 来自图注/文件名），第三项的「章末定义提取」经测量否决（R14/R17 已取消），现只保证「无定义脚注回退圈码」。均写入 `docs/md-generation-paradigm.md` 作为对上游数据的约束，不在渲染层强制。
- [x] **派生适配**：`strip_markdown` 跳过 front matter（`strip_front_matter`）与 HTML 注释。`pdf_generator.py` 无任何调用方（历史遗留），未动。
- [x] 补单测：`TestStructuredToc` 8 例（front matter `yaml.safe_load` 合法、500 上限、每条链接有锚点等）；TXT 首行/注释清理在 `test_render_report.py::TestStripMarkdown`，页锚点不计守恒在 `test_assemble.py::ConservationUpperBoundTests`。

**实测（2026-12-10）**：全量 `pytest` 1314 passed；真实书《图表解中医备考丛书 中医内科学》重出：front matter 出版社/年份/ISBN 抽取正确、`author: ""`；3 章 + 1 小节；345 个页锚点、4 个 `ch-*` 锚点、4 条目录链接；守恒比 1.0019；overall pass。TXT 首行 `前言`，无 `---`/`<!--`。

验证：
```bash
python -m pytest tests/test_publish_clean.py tests/generation/ tests/test_output_identity.py -q
python -m pytest -q -x
```
回滚点：commit `fa22322`。

## S10 测试清理 + 文档回写 + 阶段 B 验收

- [x] 删 `tests/test_epub_generator.py`、`tests/generation/test_cover.py`、根 `test_semantic.py`；`test_render_report.py::TestPackEpub`、`test_metadata.py::OpfMetadataTests` 删除。
- [x] **把 `CleanTests` 中仍适用 MD 的清洗断言迁到 `tests/test_publish_clean.py`**（23 passed，不丢覆盖）。
- [x] 更新 README / CONTEXT.md / `docs/CONTEXT_PITFALLS.md`（交付门改三绿 + EPUB 历史条目说明）/ `docs/RESTORE.md`（删 epubcheck/Java/字体行）/ `.trellis/spec/backend/runtime-regression-contracts.md`（staging 表述去 EPUB）。`docs/CONTEXT_STATUS_HISTORY.md`、`docs/quality-audit-2026-10-07.md` 是历史快照，不改写。
- [x] 新增 `docs/md-generation-paradigm.md`：R1-R16 顺序与幂等约束、front matter 字段契约、agent → EPUB3 映射表。
- [x] 附带修：`scripts/health_report.py` 的 venv 依赖清单去掉已删依赖 `markdown`（否则体检误报缺依赖）。
- [x] **终审修复（trellis-check 发现）**：`core/quality_scan.py` 的就绪度判据只认旧体例——`_READY_TOC_LINK` 只匹配 `- [x](#id)` 无序列表、空节判定把 `<!-- page:N -->`/`<a id>` 当正文，导致新产物 `toc_links`/`empty_sections` 恒为 0（静默显示通过）。已改为兼容有序列表 `1. [x](#id)`，`_next_content_line` 跳过空行/HTML 注释/裸锚点行；补新体例用例（`test_structured_toc_links_counted`、`test_structured_dead_toc_link_flagged`、`test_empty_section_ignores_page_markers_and_anchors`）。
- 遗留：`docs/architecture.json` / `docs/batch_ocr-architecture.html` 是 archify 预渲染快照（12-08），仍画着 EPUB 节点，未重新生成——不影响运行与契约，下次用 archify 时一并重出。

**阶段 B 验证（体例 + 质量效果）——2026-12-10 实测通过**：

用 `output/_phase_b_check.py`（临时脚本，产物落 `output/_phase_b/<key>/`）对三本书重出：

| 书 | 类型 | 页 | 章 | 模式 | 交付 | 目录/锚点 | 页锚点 | 备注 |
|---|---|---|---|---|---|---|---|---|
| 图表解中医备考丛书 中医内科学 | 教材 | 361 | 3 | llm | pass | 4/4，孤儿 0 死链 0 | 345（唯一 345） | `author: ""`（抽不到不猜）；72 张远程签名图（u2-ocr 数据问题） |
| 马克思主义思想辞典 | 学术 | 680 | 262 | glm_headings | pass | 500（截断）/732，死链 0 | 896（唯一 666） | 截断提示存在，孤儿锚点属预期 |
| 牛津法律理论词典 | 扫描件 | 291 | 17 | glm_headings | pass | 34/34，孤儿 0 死链 0 | 148（唯一 139） | 过半页被跳过（目录/空页/图表占位，守恒口径排除） |

自动断言（全部通过）：front matter 为合法 YAML 且字段齐备、空值写 `""` 不写 `null`；
目录死链 0；非截断时孤儿锚点 0；页锚点单调不减、范围不越界；脚注引用无定义 0；
无 `## 书签` 残留；本地图片无空 alt；超长行 ≤2000；TXT 首行非 `---` 且无 HTML 注释。
人工抽查：三本文首 front matter / 目录 / 首章锚点 / TXT 开头均符合契约。

**实测中确认的两条口径（已写进 `docs/md-generation-paradigm.md`）**：
① 一页可带多个页锚点（多个章边界落在同一页），page-list 取首次出现；
② 目录截断（500 条）时孤儿锚点是预期结果，不是缺陷。
③ 已知数据问题：u2-ocr 页带云端签名图 URL（空 alt、会过期），属引擎层未落本地图片，渲染层不处理。

```bash
python -m pytest -q   # 2026-12-10：1320 passed, 75 subtests passed
```

## 最终验收命令

```bash
# 1. 全量测试
python -m pytest -q
# 2. EPUB 残留（只允许 legacy/注释）
grep -rn "epub" core/ main.py gui.py scripts/ --include=*.py | grep -vi "legacy\|历史\|迁移"
# 3. 存量未被改动 —— output/ 不受 git 跟踪，用 mtime 快照验证
python - <<'PY'
import os,glob,hashlib
files=sorted(glob.glob('output/books/markdown/*.md'))
print('md count:', len(files))
print('sha256:', hashlib.sha256(''.join(f+str(os.path.getmtime(f)) for f in files).encode()).hexdigest()[:16])
PY
# 4. 版本已递增
grep -n "OUTPUT_RULES_VERSION = " core/output_identity.py
# 5. 清洗幂等
python -c "from core.text_utils import clean_publish_markdown as f; a=f('# A\n\nx\n'); b=f(a); print('IDEMPOTENT:', a.strip()==b.strip())"
# 6. 体例自检（新生成样书）
python - <<'PY'
import re
t=open('output/books/markdown/<样书>.md',encoding='utf-8').read()
assert t.startswith('---\n'), 'front matter missing'
toc=re.search(r'<!-- toc:begin -->(.*?)<!-- toc:end -->',t,re.S)
links=re.findall(r'\]\(#([^)]+)\)',toc.group(1)) if toc else []
ids=set(re.findall(r'<a id="([^"]+)"></a>',t))
print('toc:',len(links),'ids:',len(ids),'orphan:',len(ids-set(links)),'dead:',len(set(links)-ids))
print('pages:',len(re.findall(r'<!-- page:\d+ -->',t)))
PY
```
