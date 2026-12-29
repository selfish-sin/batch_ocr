# PaddleOCR-VL 1.8 模型升级与旧卡 ID 兼容

## Goal

把飞桨 AI Studio 文档级卡从 `PaddleOCR-VL-1.6` 升级到官方 1.8，卡片 ID 同步升到 `paddleocr-vl-1.8`，并保证旧 ID 在既有配置与历史记账中仍可解析。

## Background / Evidence

- 官方文档《异步 API 使用文档》（https://ai.baidu.com/ai-doc/AISTUDIO/fml7mozw5，2026-12-03 更新）明确列出 `POST https://paddleocr.aistudio-app.com/api/v2/ocr/jobs` 的 `model` 可选值含 `PaddleOCR-VL-1.8`，与项目现有端点、请求/结果结构一致。
- 1.8 搭载 PP-DocLayoutV4，OmniDocBench v1.6 97.44、生僻字 47.92→98.91；`optionalPayload` 兼容现有三个开关，几何形变矫正 `useLayoutDeform` 默认关闭，本次不擅自开启。
- 讯飞 `xoppaddleocrv16` 无对应 v18 模型 ID（查证无 `xoppaddleocrv18`）；本地经典 PaddleOCR 已下线且 1.8 属 VL 系列，两者不改。

## Requirements

- 卡片 `id` / `name` / `model_id`、`config.yaml` 的 `paddleocr_vl.model` 与 `lane_order`、适配器 `DEFAULT_MODEL` 全部升到 1.8。
- 引擎白名单、协议表、Key 环境变量表、别名表、GUI 探针分派、连接测试、体检脚本同步到新 ID。
- 旧 ID `paddleocr-vl-1.6` 作为兼容别名保留：出现在 `config.yaml` 的 `slots.ocr` / `lane_order` / `fallback_order`、`model_cards.json` 或历史记账中时，仍能解析到 `paddleocr-vl` 引擎与 `PADDLE_AISTUDIO_TOKEN`，且与新 ID 同现时不重复建 lane。
- 不改请求协议、切块策略、账本结构、错误分类；不新增真实 API 调用。

## Acceptance Criteria

- [ ] 所有现行配置与源码默认模型为 `PaddleOCR-VL-1.8`，卡片 ID 为 `paddleocr-vl-1.8`。
- [ ] 旧 ID 兼容有显式测试覆盖（配置归一化、白名单、协议、Key 映射、去重、引擎别名）。
- [ ] 全量 `pytest tests/` 通过，`scripts/health_report.py` 0 警告 / 0 失败。
- [ ] CONTEXT.md 同步刷新；改动按逻辑单元提交，未 push。
- [ ] 如实说明：未使用真实 Token 做 1.8 在线解析探针（零额度消耗）。
