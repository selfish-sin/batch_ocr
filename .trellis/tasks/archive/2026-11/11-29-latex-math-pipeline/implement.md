# Implement — 执行清单

> 每完成一个阶段：跑定向测试 → 提交 → 再进下一阶段。同根因失败 2 次即换策略。
> 实际测试文件为 `tests/test_mineru_api.py`（P1 用例并入该文件，未另建 `test_mineru_math.py`）。

## P1 解析层（`core/mineru_api.py`）

- [x] `_NON_TEXT_KEYS` 增 `text_format` / `path` / `latex` / `equation` / `page_header` / `page_footer`
- [x] `_walk_text` dict 分支：`latex` 字段 → 去已有 `$` 后返回 `$...$`（放在 `content` 之前）
- [x] `_render_block` equation 分支：`strip("$")` 后再包 `$$`
- [x] 新测并入 `tests/test_mineru_api.py`：行内 / 块级 / 不泄漏
- [x] `python -m pytest tests/test_mineru_api.py -q` 绿（87 passed）
- [x] 提交 1（`fe98fcd`）

## P2 清洗层（`core/text_utils.py`）

- [x] 新增 `hold_math_spans` / `release_math_spans` / `delimit_bare_latex`
- [x] `_strip_latex` 改为「定界 → 保护 → 清区间外 → 还原」
- [x] 旧 `_strip_latex` 逻辑改名 `_strip_latex_residue`，行为不变
- [x] 更新 3 条契约测试 + 新增幂等/货币/`\frac` 不拆测试
- [x] `python -m pytest tests/test_epub_generator.py tests/test_output_readability.py tests/generation -q` 绿（268 passed）
- [x] 真实样本验证：`python -c` 对 2435 第 24 页原文跑 `clean_publish_markdown`，公式完整、无 `latex` 残留
- [x] 提交 2（`be0adf1`）

## P3 EPUB MathML（`core/epub_generator.py`）

- [x] `_math_to_mathml(latex, display)`，失败降级 `span.math-raw`（缺依赖时 `logger.warning` 一次）
- [x] `_chapter_to_xhtml`：markdown 前 hold，后处理完 release
- [x] 降级路径先 release 再 `_degrade_to_safe`
- [x] CSS 追加公式样式：`math` / `math[display="block"]` / `.math-raw`
- [x] 单测：含 `$$..$$` 的章节能产出 `<math`，且 `ET.fromstring` 校验通过
- [x] 提交 3（`c24ef93` + 后续 `4dda4b5` / `98cab3f` / `d4585de` 三个修补）

## P4 存量迁移（`scripts/latex_delim_backfill.py`）

- [x] 脚本实现（dry-run 默认、`--apply` 才写、自动备份库）
- [x] dry-run 抽 20 页人工核对：无中文卷入、无 `lateximages/`
- [x] `--file-id 2435` 先单本 apply，重出该本，人工看 md
- [x] 全量 apply（2149 候选页 / 1893 页实际改动 / 48 本）
- [x] 幂等复跑：0 改动（2026-11-30 复验）
- [x] 提交 4（`9724104`）

## P5 重出与验收

- [ ] 42 本 `--stages output --force`
      ▶ 只完成 3 本（泛函分析 / 高观点下的初等数学 / 解析数论史），其余 45 本等用户决定
- [x] 泛函分析 epubcheck = No errors or warnings
- [x] 抽查 3 本：`latex` 字样 0、`\frac` 数量与库内一致
- [x] `python -m pytest tests/ -q` 全绿
- [x] CONTEXT.md + 坑点 86 回写
- [ ] 提交 5 / 归档（等用户确认后执行）

## 回滚

- 库：`output/batch_ocr.backup_before_latex_backfill.db`
- 成品：`output/books/**` 由 git 忽略，重出即可；代码 `git revert` 对应提交
