# 修复《无身体的器官：论德勒兹及其推论》EPUB 质量问题

## Goal

修复单本成品 EPUB 及其同源 MD/TXT 的 P0 推理残留、P1 章节切分失衡与脚注未结构化、P2 元数据/landmarks/ch0 混排、P3 CSS 冗余，使成品可交付。用户价值：拿到内容完整、目录可用、脚注可跳转、书架信息正确的 EPUB。

## Confirmed Facts（查证结论，含对上一轮诊断的纠正）

- 目标：`output/books/epub/无身体的器官：论德勒兹及其推论.epub`（file_id=2846，407 页，源 PDF 在 `C:\Users\21886\Downloads\`，存在）。证据见 `research/diagnosis-evidence.md`。
- P0 根因：`pages` 表第 37/39/223/225 页的 `ocr_text`/`ocr_md_text` 是 MinerU 对**空白页**返回的英文推理残留（特征串 `The Ground Truth image displays a single, solid horizontal line`），EPUB/MD/TXT 各 4 处。
- **纠正 1**：源 PDF 这 4 页渲染后像素统计为纯空白（非白像素 0～0.004%，深色像素 0，内嵌文本长度 0），原文从未存在。"原文丢失需回源重 OCR"不成立；重跑只会再得空白。
- **纠正 2**：epubcheck 已装（`tools/epubcheck/epubcheck-5.3.0/epubcheck.jar` + Java 17），可做 0 错 0 警硬验收。
- 污染为系统性问题：全库 78 页 / 32 个 file_id 同类 MinerU 幻觉，本次按用户决定只修这一本。
- 结构基线：manifest 28 / spine 24 / nav 26 / chapter-0~23，正文 233,002 字符；mimetype 首位且 STORED。
- 脚注基线：545 个圈码，其中段首注释块约 264 段、正文内嵌引用 212 段；`noteref`/`aside` 均为 0。
- 证据锚点：ch20=36,459 字 / ch21=34,140 / ch22=29,899（合计 43.1%）；ch1=4,240 / ch2=476 / ch18=7,310 / ch19=524。

## Requirements

1. **P0 清空污染（R1）**：EPUB/MD/TXT 中 4 段英文推理残留清零；DB `pages` 表该文件 4 页的 `ocr_text`/`ocr_md_text` 置空（忠实还原空白源页）。
2. **P1 重切大章（R2）**：ch20/ch21/ch22 按 `research/diagnosis-evidence.md` 中人工确认的 15 个小节标题切成子章；nav.xhtml 目录同步；排除清单中的正文断句/脚注/索引误判。
3. **P1 脚注结构化（R3）**：约 264 个段首圈码注释块转 `epub:type="noteref"` 引用 + `epub:type="footnote"` 的 `aside`，可点击跳转；CIP 页分类圈码与无法配对的正文引用保守保留，不制造空链接。
4. **P2 元数据（R4）**：OPF 补 `dc:creator`（斯拉沃热·齐泽克）/ `dc:contributor`（吴静），值取自 ch0 版权页原文，不猜。
5. **P2 landmarks（R5）**：nav.xhtml 的 `frontmatter` 不再以"封面"之名指向前言+版权页的 chapter-0，改为语义正确标注。
6. **P2 ch0 拆分（R6）**：版权页/CIP 与前言拆成不同 XHTML（或至少解除 `body class="copyright"` 整章套用），避免前言被压成版权页小字号。
7. **P3 CSS（R7）**：main.css 删除本书无关的中药学模板注释与规则（`.formula`/`.f-comp`/`blockquote.yw`/「复方块」「原文三段式」「证型」）。
8. **范围约束（R8）**：只动这本书的成品及其页面文本；不改通用出书代码、不改 schema、不批量处理其他 31 本书。
9. **可回滚（R9）**：改前原 EPUB/MD/TXT + DB 留可恢复备份与 MANIFEST；禁止静默删除或覆盖。

## Technical Notes

- 一次性成品修复（解包 EPUB → 定点改 → 重打包），不走通用 `core/generation/pipeline.py`：后者会触发 `OUTPUT_RULES_VERSION`、影响全库，且可能重调 LLM（花钱、结果不确定），与"零额度、只修一本"相悖。详见 `design.md`。
- 不调 LLM、不花 OCR 额度。
- DB 写入走受控路径，动 DB 前确认程序未占用；只置空 4 页两列，不碰其他行。
- EPUB3 的 24 个 XHTML 带 `<!DOCTYPE html>`，以 epubcheck 实测判定是否可接受，不预先假设违规。
- 字符守恒口径：除明确清空的 4 段污染外，正文字符逐章改前改后一致（加标签/移章不改字）。

## Out of Scope

- 全库其余 31 本 / 74 页的 MinerU 幻觉文本清理（仅登记，另立任务）。
- 通用出书管线、结构层、缓存 key、`OUTPUT_RULES_VERSION` 的任何改动。
- 源 PDF 的重 OCR / 重排版 / 内容校勘。
- 索引条目重排（仅作为非标题排除项保留原样）。
- `model_cards.json` 与 `.arts/` 的既有未提交改动（保留原样，不 add/不提交；已确认无明文 Key）。

## Acceptance Criteria

- [ ] **AC1** 4 段英文推理残留：EPUB/MD/TXT/DB 四处均零命中（特征串 grep）。
- [ ] **AC2** DB 该文件第 37/39/223/225 页 `ocr_text`/`ocr_md_text` 为空串，其余页字节不变（有前后对比证据）。
- [ ] **AC3** 重切后 ch20-22 不再 3 万字级；新 nav 目录与 manifest/spine 完全对齐，epubcheck 0 错 0 警。
- [ ] **AC4** 脚注：`noteref` 与 `aside` 成对，每个 href 指向存在的 id；CIP 圈码未被误标；每章抽 2 条共 ≥10 条核对注释内容无错位。
- [ ] **AC5** OPF 含 `dc:creator`/`dc:contributor` 且值来自版权页原文；landmarks 语义正确；ch0 不再整章 copyright 样式。
- [ ] **AC6** main.css 中药学模板规则与注释零命中。
- [ ] **AC7** 字符守恒：除 4 段污染外逐章字符数改前改后一致（逐章对比清单）。
- [ ] **AC8** 备份目录存在且 MANIFEST 哈希可复原；改动有 commit（`<type>(<scope>): <desc>`），未混入 `model_cards.json`/`.arts/`。
- [ ] **AC9** 按 M 级归档回写 CONTEXT.md（成品修复状态 + MinerU 空白页幻觉坑点 + 判定手法）。

## Open Questions

无阻塞性问题。范围（只修一本）、重切粒度（按内部小节切）、修复策略（清空而非重 OCR）均已由用户 2026-12-07 确认。
