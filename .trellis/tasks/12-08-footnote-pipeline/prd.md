# C3 脚注结构化进管线

## Goal

把上一轮单本脚本的脚注结构化能力收进 `core/epub_generator`，让新出/重出的书自动产出 `noteref`/`aside`（修 F8）。父任务：`../12-08-doc-generation-quality-hardening/`。

## Requirements

1. 新增 `_structure_footnotes(body_html, chapter_tag)`：段首 `①-⑩` 注释块 → `<aside epub:type="footnote" id="fn-{tag}-{seq}">`；正文同号引用 → `<a epub:type="noteref" href="#fn-...">`。
2. 接入 `_chapter_to_xhtml`，在 HTML 生成后、写文件前调用。
3. 开关 `EpubOptions.footnote_structuring`（默认开）；关闭时行为与现状一致。
4. front_matter/CIP 页跳过；无法配对的引用保守保留原文，不造空链接。

## Dependencies

无。C4 依赖本任务完成。

## Acceptance Criteria

- [ ] 段首圈码成 aside、正文引用成 noteref；href 全部命中 id。
- [ ] CIP 页零 aside/noteref；无法配对的引用保留原文。
- [ ] 开关关闭时输出与改造前字节一致。
- [ ] 《无身体的器官》回归：assert 264 aside / 273 noteref（与上轮单本脚本一致）。
- [ ] 定向 + 全量 pytest 通过；epubcheck 0 错 0 警；commit。
