## 目标
彻底禁用虚拟锚机制并清理所有残留死代码、过时测试与文档不一致。清理后 3 个失败测试转为符合新行为，全测试套件通过。

## 范围确认（前置发现，避免误删）
- `outline`（来自 `extract_outline_from_pages`）**不能删**：`_clean_pages_for_chaptering` 还把它喂给 `apply_outline_promotion`（line 366）和 `keep_norms`（line 343）做标题提升。只删「虚拟锚消费 outline」这一处（line 1033-1034）。
- CSS 里**没有** `.virtual` 规则（grep 无匹配）——只有 CONTEXT.md line 76 声称有。文档错，改文档即可。

## 改动清单

### 1. `core/epub_generator.py`
- **删 `_inject_virtual_anchors` 函数**（line 373-382）—— no-op 空壳，删掉。
- **删 `save_epub_output` 里对它的调用**（line 1033-1034 `chapters = _inject_virtual_anchors(chapters, outline)`）。
- **删 `_build_nav` 死分支**（line 930 `li_cls = ' class="virtual"' if not ch.get("in_spine", True) else ""`）→ `<li>` 直接写，不再带 li_cls。
- **删 `_build_ncx` 空实现**（line 982-984）—— 已弃用、无调用。
- **改注释/docstring**（去掉虚拟锚相关表述）：
  - line 15 docstring「9. 虚拟锚机制已禁用…」→ 删该条，后续编号不动或重排（docstring 是说明性，可删该行）。
  - line 336「供虚拟锚补缺失章」→ 改为「供 apply_outline_promotion 标题提升用」。
  - line 839「全部章进 spine（虚拟锚已禁用，无空壳章）」→ 简化为「全部章进 spine」。
  - line 864「spine：全部章（虚拟锚也进，保证 nav 引用合法）」→ 简化为「spine：全部章（nav 引用必须指向 spine item）」。
  - line 1136 `save_epub_from_text` docstring「分章/目录/虚拟锚/品注/降级/验收」→ 去掉「虚拟锚」。
- **保留** `outline` 的提取与 `apply_outline_promotion` 调用不动。

### 2. `tests/test_epub_generator.py` —— 3 个失败测试改新行为
- **`test_virtual_anchor_for_missing_outline`**（line 158-183）：缺失的「第二章」不再进 nav（合理：正文真没有）。改断言为：nav 不含「第二章」；nav 含「第一章/第三章」；manifest==spine 仍一致（EPUB3 合规）。测试名/语义改叫 `test_missing_outline_entry_not_in_nav`。
- **`test_virtual_anchor_in_spine_and_marked`**（line 185-207）：虚拟锚灰显已不存在，测其剩下的有用不变量——EPUB3 manifest==spine 一致性。改名为 `test_manifest_spine_consistency`，只保留 manifest==spine 断言，删 virtual 相关。
- **`test_h3_nav_nested`**（line 224-241）：level-3 在 `_split_chapters` 里已设计为「留在章内 md 渲染为 `<h2>`，不开新章、不进 nav」（line 489 注释）。当前 nav 平铺且不含 level-3 条目，嵌套已不适用。改为断言：「第一节/第二节」不出现在 nav，而是出现在 `chapter-0.xhtml` 内（作为 `<h2>`）；nav 只含「第一章 起」一条。
- 文件顶 docstring（line 1）「…虚拟锚…」→ 去掉「虚拟锚」字样。

### 3. `CONTEXT.md`
- line 40 文件索引 epub_generator 描述：「分章+虚拟锚+nav+…」→ 去掉「虚拟锚」。
- line 71 整段「虚拟锚」说明 → 改为一句：印刷目录（`extract_outline_from_pages`）有条目但正文匹配不到（OCR 丢字）时，**不再补占位章**，缺失条目不出现在 nav（避免尾部大量空壳文件）；outline 仅用于 `apply_outline_promotion` 标题提升。
- line 76「内嵌中文 CSS（含 `.virtual` 灰显、…）」→ 删「`.virtual` 灰显」（CSS 实际无此规则）。
- line 74「nav 里 level 3 嵌套到父章 `<ol>` 内」→ 改为「level 3 标题留在章内渲染为 `<h2>`，不单独进 nav」。

## 不改的部分（明确边界）
- `save_epub_from_text` / `save_epub_from_file` 未接进 CLI/GUI——本轮不动（用户只问虚拟锚清理；通用入口接线是独立后续）。
- `server.py` 不支持 epub 选格式——已知缺口，CONTEXT.md 已记，不动。
- `main.py:678` 不传 `options`/`cover_path`——独立后续，不动。

## 验证
- `python -m pytest tests/test_epub_generator.py -q` → 全绿（0 失败）。
- 全套测试 `python -m pytest -q` 不引入新失败。
- grep 确认 `virtual` / `in_spine` / `_build_ncx` / `_inject_virtual_anchors` 在 `core/`、`tests/`、`main.py`、`server.py`、`gui.py` 中已无残留（docstring 里的历史叙述可留最少一句，但函数和分支全删）。

## 风险
低。改动是纯删除死代码 + 改测试断言，不改 EPUB 生成主逻辑（分章/清洗/脚注/nav 平铺/epubcheck 验收都不动）。非虚拟锚场景的 EPUB 输出字节级不变。