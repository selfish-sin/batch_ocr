# 接入 DeepSeek-OCR — Implementation Plan

## 执行清单
1. [ ] `config.yaml`：在 `ocr.engines` 下加 `deepseek` 段（enabled true / api_key_env SILICONFLOW_EVAL_KEY / base_url `https://api.siliconflow.cn/v1/chat/completions` / model `deepseek-ai/DeepSeek-OCR` / prompt `"<image>\nFree OCR."` / rpm 60 / request_timeout 60 / max_image_side 2200 / strip_marks true）；更新 siliconflow 下线注释为「旧 siliconflow 退役，新增 deepseek」。
2. [ ] `core/extra_engines.py`：import `OpenAICompatOCREngine`，加 deepseek 构建分支（读 `engines_cfg.get("deepseek")`，缺 Key 跳过不抛），docstring 更新。
3. [ ] `main.py`：`_extra_card_keys` 加 `"deepseek": "deepseek-ocr"`。
4. [ ] `core/engine_lanes.py`：`AUTO_POOL_ORDER` 加 `deepseek-ocr`、`_AUTO_SPEED_WEIGHT` 加 `"deepseek-ocr": 4.0`、`_AUTO_CARD_KEY_ENV` 加 `"deepseek-ocr": ("SILICONFLOW_EVAL_KEY",)`；`RETIRED_CARDS` 不动（旧 siliconflow-ocr 继续退役）。
5. [ ] `gui.py:6772` retired 集合确认只含旧 `siliconflow-ocr`，新卡不被过滤。
6. [ ] `model_cards.json`：加 `deepseek-ocr` 视觉卡（**不碰 u2-ocr 明文 Key**）。
7. [ ] 单元 + 集成验证：`pytest tests/test_extra_engines.py tests/test_engine_lanes.py tests/test_main_engine_selection.py tests/test_auto_dispatch.py`；真实冒烟单页。
8. [ ] 安全门禁：`git diff | grep 'sk-'` 为空 → 但 u2-ocr 用户未脱敏，先只提交**不含 model_cards.json 的代码/配置批次**，等用户脱敏后再单独提交卡片。
9. [ ] 回写 CONTEXT.md 接入状态 + 坑点 81 补「已接入」；S 级文档更新不需新坑点。

## 验证命令
- `pytest tests/test_extra_engines.py tests/test_engine_lanes.py tests/test_main_engine_selection.py tests/test_auto_dispatch.py -q`
- `powershell -File scripts/verify.ps1 -Quick`
- 冒烟：构造 router 用 `_jobs/siliconflow_ocr_eval/samples/constitution_p07_body_dense.png`，assert engine == `deepseek`。
- `git diff -- config.yaml core/extra_engines.py main.py core/engine_lanes.py gui.py | grep sk-` → 空。

## 提交策略（关键）
- **批次 1（现在可提交）**：4 个代码文件 + config.yaml + 文档；不含 model_cards.json。
- **批次 2（等用户脱敏后）**：model_cards.json 新卡；提交前 `git diff model_cards.json | grep sk-` 必须为空。
- 全程不碰 `SILICONFLOW_API_KEY`、不动 u2-ocr 卡内容、不 push。

## 切片
- 无生产代码切片交叉：步骤 1-6 改不同文件，可顺序编辑；步骤 7-9 验证与归档。
