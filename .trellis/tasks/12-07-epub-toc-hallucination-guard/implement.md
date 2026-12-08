# 执行计划：目录层次 + 幻觉拦截判据

## 前置

- 重读 `.trellis/spec/backend/error-handling.md`（错误类型/降级链）、`quality-guidelines.md`。
- codegraph 已查：`_write_document_pages`(main.py:940) → `assess_ocr_quality`(ocr_router.py:89)；`_extract_sections`(epub_generator.py:342) → `_build_nav`(:1150)。无重复实现。
- git 工作树仅有 `model_cards.json`/`.arts/` 既有改动，不混入本任务 commit。

## 步骤

### A. 幻觉拦截判据（先做，纯代码可独立验收）

1. 在 `core/ocr_router.py` 加 `_is_model_reasoning_leak(text)`，按 design.md 三条组合判定；在 `assess_ocr_quality` 的纯文本分支调用，命中返回 `(False, "model_reasoning_leak")`。
2. 写单测（`tests/test_ocr_router.py` 或同目录）：
   - 从 DB 取 78 页真实污染文本（至少覆盖 4 个变体：含/不含 `Hence, the OCR result is inconsistent`），断言全部 `not ok`。
   - 反例 ≥3：纯英文段落、英文参考文献、中英混排术语表，断言 `ok`。
   - 空串/短英文仍按原逻辑（不误伤）。
3. 定向 pytest → 全量 pytest → commit（`<type>(<scope>): <desc>`）。

### B. 目录层次（成品修复）

4. 备份当前 EPUB 到 `output/_custom/archive_epub_toc_<stamp>/`，写 MANIFEST（SHA-256）。
5. 解包 EPUB，按 design.md 路径 B：
   - 合并 15 子章回 3 大章，子章标题 `<h2>` → `<h3 id="slug">`（slug 与 nav href 同源）。
   - 脚注 id 从 `fn-<子章号>-*` 改为 `fn-<大章号>-*`，同步所有 noteref href（避免重号：用递增序号而非直接替换章号）。
   - 重建 OPF manifest/spine（25 章）、nav 二级 `<ol>`（3 大章各含 4/6/5 子条目）。
6. epubcheck 0 错 0 警；字符守恒（相对上一轮基线 230,527 字，允许 ±0）；脚注 noteref/aside 配对复检；nav href 全命中。
7. 通过后替换正式 EPUB，复跑 epubcheck。

### C. 收尾

8. CONTEXT.md + `docs/CONTEXT_PITFALLS.md` 同步（判据 + 目录层次机制）；commit。
9. 任务归档 `task.py archive`。

## 验证命令

```bash
# 判据定向测试
python -m pytest tests/test_ocr_router.py -q

# 全量
python -m pytest tests/ -q

# epubcheck
java -jar tools/epubcheck/epubcheck-5.3.0/epubcheck.jar "output/books/epub/无身体的器官：论德勒兹及其推论.epub"

# 目录层次核对（应有 2 层 ol、15 个二级 li）
python - <<'PY'
import zipfile,re
z=zipfile.ZipFile('output/books/epub/无身体的器官：论德勒兹及其推论.epub')
nav=z.read('OEBPS/nav.xhtml').decode()
toc=re.search(r'<nav epub:type="toc".*?</nav>',nav,re.S).group(0)
print('ol层数:',toc.count('<ol>'),'二级条目:',len(re.findall(r'<ol><li>.*?<ol>',toc,re.S)))
PY
```

## 风险点

- 合并章时脚注 id 重编号最易出错：必须全量复检 `href="#fn-*"` 都有对应 `<aside id>`（epubcheck 不查这个）。
- slug 生成必须与 `heading_slug` 规则一致，否则 nav 二级链接悬空（epubcheck 会报 RSC-008/RSC-012）。
- 存量 DB 78 页污染清理不在本任务默认范围；若用户要求，单列任务。
