# C1 结构层质检与小节识别

## Goal

修 F1（空壳章/巨型章）、F2（目录无层次）、F3（丛书总目误当目录）。父任务：`../12-08-doc-generation-quality-hardening/`。

## Requirements

1. `quality_gate`（`core/generation/llm_structure.py:101`）增加锚点分散度判据：章数 ≥5 时，`anchor_page` 去重数 / 章数 <0.5 → 不合格；去重数=1 且章数 ≥5 → 直接拒绝。反馈文案要能提示"可能把丛书总目/目录页误当正文"。
2. 缓存读取复核：`pipeline.generate` 命中 `load_outline_cache` 后，用同一判据复核；坏缓存按 miss 处理（只让坏书重跑 LLM，不升全局版本）。
3. 目录页证据：一页出现 ≥3 个 `第[一二三四五六七八九十\d]+卷` 且伴随书名列表 → 标为 toc_page，不参与锚点命中（修《胡塞尔》第 2 页）。
4. 小节规则提升：`assemble` 切章后，把"独立成段、≤30 字、无句末标点、非圈码/非标题"的短段落提升为 `### `，每章 ≥2 个才启用、上限 20 个；命中后由既有 `_extract_sections`/`_build_nav` 生成二级目录。开关 `generation.sections.enabled`（默认开）。
5. 章节体量后置校验：某章 <100 字且同书存在 >30000 字章 → 写 `report.quality.shell_chapters`，首版只报告不阻断。

## Dependencies

无。C4 依赖本任务完成。

## Acceptance Criteria

- [ ] 构造"8 条大纲全锚第 1 页"用例 → `quality_gate` 判不合格；正常大纲不误杀；<5 章不判。
- [ ] `_cached_outline_sane` 对 `胡塞尔` 的坏缓存判 miss；对正常缓存放行。
- [ ] 丛书总目页被识别为 toc_page；单测用真实第 2 页文本。
- [ ] 小节提升：目标书《无身体的器官》产出二级目录；反例（正文短句/脚注块/页码）不被提升；开关关闭时行为不变。
- [ ] 定向 + 全量 pytest 通过；commit。
