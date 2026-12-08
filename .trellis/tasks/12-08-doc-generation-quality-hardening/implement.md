# 执行计划：全链路质量治理

> 本任务拆为 4 个可独立验证的子任务（child），依赖关系写在各 child 的 prd.md 里，不靠树位置暗示。
> 父任务负责：跨子任务验收、全量复扫对比、最终集成审查。

## 子任务划分

| 子任务 | 覆盖缺陷 | 依赖 | 是否调 LLM |
|---|---|---|---|
| C1 结构层质检与小节 | F1/F2/F3 | 无 | 仅坏缓存 miss 时 |
| C2 清洗层与元数据 | F4/F5/F6/F7 | 无 | 无 |
| C3 脚注结构化进管线 | F8 | 无 | 无 |
| C5 决策复核链路 | 开关失效/报告噪音 | 无 | 无 |
| C4 重出与存量清理 | F9/F10 + 落地 | C1/C2/C3 完成后 | 有（子集） |

## 通用前置

- 重读 `CONTEXT.md`、`.trellis/spec/backend/{quality-guidelines,error-handling,database-guidelines,cleanup-policy}.md`、`docs/CONTEXT_PITFALLS.md` 坑点 23/83/98。
- 确认无 GUI/批处理进程占用 DB（`tasklist | grep pythonw`、DB 无 wal/shm）。
- 记录改前基线：全量 pytest 结果、`audit_epub.json`、目标书 SHA-256。

## C1 结构层（本任务最重）

1. `quality_gate` 加锚点分散度判据 + 单测（构造 8 条全锚第 1 页 → 拒绝；正常大纲 → 放行；5 章以下 → 不判）。
2. 缓存读取复核 `_cached_outline_sane`，接入 `pipeline.generate`；单测覆盖"坏缓存当 miss"。
3. 目录页识别补"丛书总目"形态；单测用《胡塞尔》第 2 页文本。
4. 小节规则提升（`assemble`）+ 开关 + 单测（误判反例：正文短句、脚注块、页码）。
5. 章节体量后置报告（先只报不拦）。
6. 定向 + 全量 pytest → commit。

## C2 清洗与元数据

1. JSON 括号配平删除 + 单测（3 层嵌套、跨行、含中文不删）。
2. `\u` 不进 LaTeX + MathML 兜底 + 单测（`\u300a` 不包 `$`；真公式 `\frac` 照常）。
3. 附件页判定 + 单测（真实 207 页样本、正常版权页不误杀）。
4. 元数据 CIP 抽 creator/contributor + `dc:contributor` 写入 + 单测（中英格式、译者不冒充作者）。
5. 定向 + 全量 pytest → commit。

## C3 脚注结构化

1. 移植 `convert_footnotes` 到 `core/epub_generator`，接 `_chapter_to_xhtml`，加 `EpubOptions.footnote_structuring`。
2. 单测：段首圈码成 aside、正文引用成 noteref、CIP 页跳过、开关关闭时不变。
3. 用《无身体的器官》回归：264 aside / 273 noteref 与上轮单本脚本一致（±可解释差异）。
4. 定向 + 全量 pytest → commit。

## C4 重出与清理

1. 备份 DB（sqlite backup）与目标成品。
2. 清 DB：78 页幻觉 + 110 页 JSON 残渣页置空；前后对比证据。
3. `reoutput_books.py --dry-run` 出计划（列出书单、预估 LLM 调用），**给用户确认后**再 `--apply`。
4. 重出子集 → epubcheck 全部 0 错 0 警。
5. 目标书《胡塞尔著作集 第4卷》重点验收：章数、creator/contributor、无 JSON/乱码、目录层次。
6. 全量复扫 `audit_epub.py`，产出改前/改后对比表。
7. 全量 pytest → commit。

## 验证命令

```bash
# 全量测试
python -m pytest tests/ -q

# 结构层定向
python -m pytest tests/generation/test_llm_structure.py tests/generation/test_assemble.py -q

# epubcheck
java -jar tools/epubcheck/epubcheck-5.3.0/epubcheck.jar "<epub>"

# 全量复扫
python ".trellis/tasks/12-08-doc-generation-quality-hardening/research/audit_epub.py" .
```

## 风险点

- 锚点分散度阈值过严会误杀合法书（短文/组诗/多章同页）。首版阈值保守，先只杀极端；实测后调。
- 小节规则提升有误判风险（正文短句被当标题）。必须"每章 ≥2 个才启用"，并提供开关。
- 重出会覆盖成品，必须走 `reoutput_books.py` 自带的归档；不手工删。
- 脚注结构化改所有新书格式，epubcheck 与阅读器跳转需实测。
