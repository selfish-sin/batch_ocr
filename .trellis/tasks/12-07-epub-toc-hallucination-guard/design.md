# 技术设计：目录层次 + 幻觉拦截判据

## 交付物 1：目录层次（目标 EPUB）

### 路径决策（对比后定案）

| 路径 | 做法 | 保住上一轮 P0-P3？ | 结论 |
|---|---|---|---|
| A 从 MD 重出 | 用已修 MD（`### ` 齐全）走 `save_epub_from_file`/`pack_epub` | ❌ MD 不含 `aside` 脚注、ch0 拆分、`dc:creator`/contributor、CSS 清理——这些是上一轮直接改成品 EPUB 的，重出会全丢 | 弃用 |
| **B 成品合并章（选定）** | 在上一轮修好的 EPUB 解包目录上，把 15 个独立子章合并回 3 个大章，小节标题改回章内 `### `；复用原生 `_extract_sections` + `_build_nav` 生成二级目录 | ✅ 所有成品层改动原样保留 | **采用** |

### B 的具体改法

1. 备份当前 EPUB（新归档目录，不动上一轮备份）。
2. 解包，识别 3 个大章及其子章：`chapter-21`→`chapter-25`（科学，4 子）、`chapter-26`→`chapter-32`（艺术，6 子）、`chapter-33`→`chapter-38`（政治，5 子）。大章本体分别是 21/26/33。
3. 对每个大章：把子章正文按原顺序接回大章末尾；子章的 `<h2>小节名</h2>` 改为 Markdown 语义 `### 小节名`（在 XHTML 里直接 `<h3 id="...">`，id 用 `heading_slug` 同源规则生成，需与 nav href 一致）。
4. 重建 OPF manifest/spine（章数 40→25：去掉 15 个子章文件）、nav：
   - 一级：25 章（0 版权页、1 前言、2-20 原章、21 科学、22 艺术、23 政治、24 附录）
   - 二级：科学 4 条 / 艺术 6 条 / 政治 5 条，共 15 条，href 指向 `Text/chapter-21.xhtml#<slug>` 等
5. 脚注 id 前缀/references 随章号变化需重编号（子章合并回大章后，原 `fn-22-*` 等要改成 `fn-21-*` 并同步 href），避免悬空。
6. 重打包 + epubcheck + 字符守恒（相对上一轮交付基线）。

### 落点为什么是 nav 二级而不是"独立章平铺"

`_extract_sections`（`core/epub_generator.py:342`）与 `_build_nav`（`:1150`）已实现章内 `### ` → `<h3 id>` → nav 嵌套 `<ol>`，是全项目既有约定；手工在成品 nav 拼 `<ol>` 会与该约定分叉，后续重输出又变回平铺。B 路径直接产出与原生管线同构的成品。

## 交付物 2：MinerU 空白页幻觉判据

### 落点

`core/ocr_router.py:89` `assess_ocr_quality(text, image)` —— 逐页与文档级（`main.py:954` `_write_document_pages`）共用，改一处不产生判据分叉。文档级无 image，只走纯文本分支。

### 判据设计（保守组合，不单凭英文定罪）

新增内部函数 `_is_model_reasoning_leak(text: str) -> bool`，仅当**全部**满足才命中：

1. 文本中存在至少一个高特异自述句式（`re.search`，忽略大小写）：
   - `The Ground Truth image`
   - `UNDERSCORE & LINE RULES`
   - `OCR result must ignore`
   - `violating the rule that` / `stylistic lines must be ignored`
2. 中文字符占比极低（如 `zh_chars / len(body) < 0.02`），排除中英混排正文。
3. 文本以英文为主（ASCII 字母占比 > 0.6），排除符号/数字页。

命中后 `assess_ocr_quality` 返回 `(False, "model_reasoning_leak")`，`_write_document_pages` 照既有逻辑 `continue`（不落库，留给逐页兜底）。

### 反例保护（防误杀）

- 合法英文页若不含上述高特异句式，条件 1 不满足 → 不命中。
- 中英对照页：条件 2 不满足（中文占比高）→ 不命中。
- 真实 OCR 幻觉样本 78 页必须全部命中（用 DB 真实文本做回归）。
- 单测至少 3 类合法页：纯英文引文、英文参考文献列表、中英混排术语表。

### 为何不改 `OUTPUT_RULES_VERSION`

该判据影响"哪些页算 done"，属识别质检；不改 chunk→章节→成品的渲染规则，也不改缓存 key 的语义（缓存 key 基于已落库页面文本，污染页不再落库，自然不进缓存）。与代码规约核对后确认版本不变。

## 回滚与验收

- 成品备份：`output/_custom/archive_epub_toc_<stamp>/`（EPUB + MANIFEST）。
- 代码改动有 commit；测试失败超过 3 次同文件 → 停下报告。
- 验收顺序（成品）：备份 → 合并章 → nav 二级 → epubcheck → 字符守恒 → 脚注链接复检。
- 验收顺序（判据）：写单测（真实污染 + 反例）→ 定向 pytest → 全量 pytest → commit。
