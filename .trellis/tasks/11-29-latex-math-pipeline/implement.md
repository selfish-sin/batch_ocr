# Implement — 执行清单

> 每完成一个阶段：跑定向测试 → 提交 → 再进下一阶段。同根因失败 2 次即换策略。

## P1 解析层（`core/mineru_api.py`）

- [ ] `_NON_TEXT_KEYS` 增 `text_format` / `path` / `latex` / `equation` / `page_header` / `page_footer`
- [ ] `_walk_text` dict 分支：`latex` 字段 → 去已有 `$` 后返回 `$...$`（放在 `content` 之前）
- [ ] `_render_block` equation 分支：`strip("$")` 后再包 `$$`
- [ ] 新测 `tests/test_mineru_math.py`：行内 / 块级 / 不泄漏
- [ ] `python -m pytest tests/test_mineru_math.py -q` 绿
- [ ] 提交 1

## P2 清洗层（`core/text_utils.py`）

- [ ] 新增 `hold_math_spans` / `release_math_spans` / `delimit_bare_latex`
- [ ] `_strip_latex` 改为「定界 → 保护 → 清区间外 → 还原」
- [ ] 旧 `_strip_latex` 逻辑改名 `_strip_latex_residue`，行为不变
- [ ] 更新 3 条契约测试 + 新增幂等/货币/`\frac` 不拆测试
- [ ] `python -m pytest tests/test_epub_generator.py tests/test_output_readability.py tests/generation -q` 绿
- [ ] 真实样本验证：`python -c` 对 2435 第 24 页原文跑 `clean_publish_markdown`，公式完整、无 `latex` 残留
- [ ] 提交 2

## P3 EPUB MathML（`core/epub_generator.py`）

- [ ] `_math_html(latex, display)`，失败降级 `span.math-raw`
- [ ] `_chapter_to_xhtml`：markdown 前 hold，后处理完 release
- [ ] 降级路径先 release 再 `_degrade_to_safe`
- [ ] CSS 追加 `.math-block` / `.math-raw`
- [ ] 单测：含 `$$..$$` 的章节能产出 `<math`，且 `ET.fromstring` 校验通过
- [ ] 提交 3

## P4 存量迁移（`scripts/latex_delim_backfill.py`）

- [ ] 脚本实现（dry-run 默认、`--apply` 才写、自动备份库）
- [ ] dry-run 抽 20 页人工核对：无中文卷入、无 `lateximages/`
- [ ] `--file-id 2435` 先单本 apply，重出该本，人工看 md
- [ ] 全量 42 本 apply
- [ ] 幂等复跑：0 改动
- [ ] 提交 4

## P5 重出与验收

- [ ] 42 本 `--stages output --force`
- [ ] 泛函分析 epubcheck = No errors or warnings
- [ ] 抽查 3 本：`latex` 字样 0、`\frac` 数量与库内一致
- [ ] `python -m pytest tests/ -q` 全绿
- [ ] CONTEXT.md + 坑点 86 回写
- [ ] 提交 5 / 归档

## 回滚

- 库：`output/batch_ocr.backup_before_latex_backfill.db`
- 成品：`output/books/**` 由 git 忽略，重出即可；代码 `git revert` 对应提交
