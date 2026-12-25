# MD → 精排 EPUB（Pandoc 路线）· PRD

- 等级：M1（用户 2026-12-26 确认）
- 路线：Pandoc 3.10 + 薄预处理 + 中文精排 CSS（用户选定；不 fork huoban）

## 需求

1. **修新体例 MD 的两处格式缺陷**（公共输出契约，两条 EPUB 路线都依赖）：
   - 章锚点 / 小节锚点 `<a id="..."></a>` 与紧随的标题行之间没有空行，CommonMark 把标题吞进 HTML 块；
   - 空字符串元数据（`author: ""`、`publisher: ""` 等）被 Pandoc 输出成空 `<dc:publisher></dc:publisher>`，触发 EPUBCheck RSC-005。
2. **新增 MD → EPUB3 转换器** `scripts/build_epub.py`（自用本地工具，不过度工程）：
   - 只支持新体例 MD（front matter `generator: "batch_ocr"`）；旧体例（`## 书签` + 中文 slug，存量 583 本）明确拒绝并提示；
   - 本机 Pandoc 3.10 渲染（表格 / MathML / 图片 / 链接 / 元数据原生），薄预处理只做 MD 体例 → Pandoc 的格式适配；
   - 中文精排 CSS 随 `--css` 打包进 EPUB；
   - 页码锚点 `<!-- page:N -->` 转 `epub:type="pagebreak"`（同页重复锚点只保留首次）+ 生成 `page-list` 导航（契约第五节写明供 page-list 使用）；
   - front matter 映射 OPF：title / author(creator) / contributor / publisher / year(date) / isbn(identifier) / language(zh-CN)。
3. **验收样书**：至少 3 本实跑并过 EPUBCheck 5.3.0（0 错 0 警）：
   - 《萨特的世纪 哲学研究》（无表格、有图、大正文量）；
   - 《Marino+ICU+诊疗学（第4版）》（1828 行表格，表格最重）；
   - 《中医外科学习题集（…“十五”期间）》（143 行表格 + 原始 HTML 表残片 + 圈码脚注）。

## 验收标准

- [ ] `render.py` 章锚点后、`text_utils.anchor_chapter_sections` 小节锚点后均空一行；Pandoc 直接转该 MD 不再残留字面 `##` 标题、目录链接全部可达
- [ ] `render_front_matter` 省略空字符串值（不写 `""`，不写 `null`）；`docs/md-generation-paradigm.md`、`OUTPUT_RULES_VERSION` 同步；单测覆盖
- [ ] `scripts/build_epub.py` 可单本 / 批量把新体例 MD 转成 `output/books/epub/<书名>.epub`；旧体例 MD 被拒绝且提示文案清楚
- [ ] 三本样书 EPUBCheck 5.3.0 **0 错误 0 警告**；章节点/表/图/MathML/目录层级在 EPUB 内核对通过
- [ ] 新增 `tests/test_build_epub.py`（预处理纯函数单测，不依赖 Pandoc 必装）通过；`scripts/verify.ps1` VERIFY OK
- [ ] CONTEXT.md、`docs/md-generation-paradigm.md`、相关测试已同步；未 push

## 不做项

- 不 fork / 不修改 huoban 源码；不引入 huoban 依赖
- 不把页底 `① 注文` 结构化成 `[^N]` 弹注脚（契约第五节与真实产物的脚注口径差另立任务；本任务只修「空元数据 / 锚点空行」两处，不扩大）
- 不重出存量 28 本新体例 MD（契约修复后新生成/主动重输出才带新格式；转换器同时兼容旧格式的两处坑）
- 不嵌入中文商用字体（保持纯系统字体栈；`--embed-font` 仅留可选参数）
- 不改 GUI / CLI `--formats`（EPUB 仍不在主流程内生成）
- 不做 `git push`
