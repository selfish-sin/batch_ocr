# 实现记录 · 12-03-page-review-vlm

## 改动文件

| 文件 | 作用 |
|---|---|
| `core/page_review.py`（新增） | 抽页、渲染、调用 VLM、解析、阈值、写报告；纯函数可单测 |
| `main.py` | `_init_page_review` / `_page_review_client` / `_submit_page_review` / `_drain_page_reviews`；`_run_output_target` 末尾提交；批次收尾 drain |
| `gui.py` | `page_review_text()`；`page_review` 事件（日志 + 阈值通知）；结算页一行；快照复制 `page_review` |
| `tests/test_page_review.py`（新增） | 12 例：默认开关、参数夹紧、抽页、JSON 容错、阈值、报告、GUI 摘要 |
| `CONTEXT.md` | 文件索引 + 当前状态 |

## 关键决策

1. **页级而不是块级**：块级需要 bbox，当前引擎都不落 `words`，永远不触发。
2. **旁路线程池**：不在 `run_output` 里同步阻塞（一本约 20s），提交到 2 线程池，
   批次收尾 `wait(..., timeout=180)` 后 `shutdown(wait=False)`。
3. **导入即关闭**：`_PAGE_REVIEW_CFG = {"enabled": False}`，只有 `main()` 的
   `_init_page_review(cfg)` 按 config 打开；否则任何直接调 `run_output` 的测试都会真打 API。
4. **同书已有报告不重复**：`books/review/<stem>.md` 存在且非 `--force` 时跳过，避免重复花钱。
5. **失败只 WARN**：缺 Key / HTTP / JSON 解析失败都不影响交付。

## 验证

- `pytest tests/test_page_review.py -q` → **12 passed**
- 全量 `python -m pytest tests -q` → **1167 passed, 7 warnings, 63 subtests**（246s）
- `scripts\verify.ps1 -Quick` → **VERIFY OK**（F821 clean）
- 真实冒烟（file_id=502，2 页，mimo）：¥0.00456，报告生成，`[EVENT] page_review` 正常；
  页面表 `count` 与 `sum(length(ocr_text))` 前后完全一致（未改库）
- 真实发现：`秦晤士报 → 泰晤士报`、`寨萨尔 → 塞萨尔`、漏「的」

## 未验证

- 完整 GUI 批次走查（结算页那行、桌面通知的实际弹出）。
- 大批量并发下复核线程池与输出池的排队表现（只有 2 线程，最坏会滞后）。
- 内容审核拒绝率（mimo 这批 10 页未遇到；Jev 曾 27%）。

## 成本

10 页实测 ¥0.024/本（平均 ¥0.0024/页）；抽 10 页 × 100 本 ≈ ¥2.4。
