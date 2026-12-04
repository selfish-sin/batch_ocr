# 决策模型前台化 - Implementation Plan

## 执行清单（每个逻辑单元当场 commit）

1. [ ] 后端契约：`core/ocr_judge.py` 加 `models_url/list_models`、generic 判分、`judge_settings.mode`，既有 Jev 行为不变 → 验证 `pytest -q tests/test_ocr_judge.py tests/test_decision_models.py`
2. [ ] 复核配置：`core/page_review.py` 的 `review_settings(config, cards=None)` 读卡优先、回落 config；`main._init_page_review` 传 cards → 验证 `pytest -q tests/test_page_review.py`
3. [ ] 配置落盘：`model_cards.json` 增加 `page-review` 卡（Key 空串）→ 验证 `git diff model_cards.json | grep 'sk-…'` 为空
4. [ ] GUI：决策页签两区块、多卡列表 + 设为当前、编辑弹窗（模型下拉/拉取/协议）、页级复核编辑 → 验证真实 Tk 冒烟截图
5. [ ] 回归：`pytest -q tests/` 全量 + 提交前 Key 复检 → 验证全绿
6. [ ] Archive：回写 CONTEXT.md（决策页签/页级复核配置来源/新坑点）→ 归档任务

## 不做项（Build 期间锁死）

- 不改 `ocr.judge` 抽样率逻辑、不改 `ocr_judge_scores` 表、不改交付判定。
- 不写 `config.yaml`；不接新 provider SDK。
- 不把明文 Key 留在 `model_cards.json`。

## 关键证据

- OpenAI models/list：`GET /v1/models` + Bearer，响应 `{"object":"list","data":[{"id":"..."}]}`（platform.openai.com/docs/api-reference/models/list，2026-12-04 核对）。
- 现有决策页签：`gui.py:8345` 起；卡片取值：`core/ocr_judge.py:225`；复核配置：`core/page_review.py:78`。
- 0 页孤儿页 bug 已另开 S 级修复并提交 `f44d58d`，不在本任务范围。
