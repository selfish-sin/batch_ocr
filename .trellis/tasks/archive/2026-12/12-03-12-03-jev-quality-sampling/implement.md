# Jev 块级质量抽查落库 - Implementation Plan

## 执行清单

1. [x] `core/database.py`：新增 `ocr_judge_scores` 表 + `add_judge_score` / `judge_summary` 方法；老库打开自动建表。
2. [x] 新增 `core/jev_sampling.py`：`judge_config` / `sample_blocks` / `crop_block` / `judge_and_store`（依赖注入 client/db，异常只 WARN，返回 `sampled` 扣每本预算）。
3. [x] `main.py`：`_init_jev_run` 每批读一次可选配置，`_ocr_worker` 成功分支按同一张图裁块判分，`_emit_jev_summary` 单独发事件；默认关、不阻塞、不改页状态。
4. [x] `config.yaml`：**不落盘修改**；`_load_config()` 内置 `ocr.judge` 默认值，避免覆盖用户本地 lane/card 改动。
5. [x] `gui.py`：结果面板新增 `result_judge_var` 行，结算页新增摘要；`settlement_snapshot` 深拷 judge 子字典防下一批覆盖。
6. [x] 测试：`tests/test_jev_sampling.py` 5 例（抽样/裁块/落库/失败隔离/默认关），`tests/test_judge_tab.py` 新增摘要与快照隔离 1 例。
7. [x] 真实调用 1 次：file_id=484/page=252（已入库 paddleocr bbox，源 PDF 在盘），`prob_yes=0.0074056`，`ocr_judge_scores` 写入 1 行且 `judge_summary` 可读。

## 提交与验证证据

- `cae51e2 feat(jev): 增加块级抽查落库层` — `pytest tests/test_jev_sampling.py -q` → 4 passed（后续扩展为 5 passed）。
- `f9c9813 feat(jev): 逐页识别接入旁路抽查` — `py_compile main.py` OK；`pytest tests/test_jev_sampling.py tests/test_page_integrity.py -q` → 21 passed；扩展后 5 passed。
- `8335036 feat(jev): 结算与结果面板显示抽查摘要` — `pytest tests/test_judge_tab.py tests/test_jev_sampling.py -q` → 7 passed。
- 定向回归：`pytest tests/test_jev_sampling.py tests/test_judge_tab.py tests/test_ocr_judge.py tests/test_page_integrity.py tests/test_batch_preflight.py -q` → 46 passed。
- 项目门禁：`powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify.ps1 -Quick` → `VERIFY OK`（F821 0、venv deps OK、无混合行尾；F401 43 条为既存提示）。
- 全量回归：`python -m pytest tests -q` → **1153 passed, 7 warnings, 63 subtests passed in 252.97s**（7 条 DeprecationWarning 均为既存 `re.split` 位置参数提示）。
