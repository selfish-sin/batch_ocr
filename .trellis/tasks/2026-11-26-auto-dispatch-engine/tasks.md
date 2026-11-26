# 自动分发引擎 — 任务清单

- [x] `core/auto_dispatch.py`：`AutoDispatchEngine`（分派 / 0 产出换人 / 取消不换 / usage 聚合）
- [x] `main._create_ocr_router`：auto 卡装配为主引擎，文档级兜底链留空
- [x] `main._resolve_ocr_card`：`auto` / `auto-dispatch` 短名
- [x] `main._document_ocr_pages`：引擎名/计费口径/切块页数取真实引擎（`_used_tag` + `billing`）
- [x] `main.run_workflow`：批次预览按首选引擎口径 + 「自动分发」顺位说明
- [x] `model_cards.json`：`auto-ocr` 卡 + `slots.ocr` 默认
- [x] `gui.py`：默认卡片补齐、`_card_has_key`、状态行引擎名、文档级判定、精度区
- [x] `tests/test_auto_dispatch.py`：15 例（分派/不换人/取消/异常/全失败/聚合/装配/run_recognize 端到端）
- [x] `config.yaml`：`ocr.auto_dispatch.document_order` 可调顺位（带依据注释）
- [x] 全量 `pytest tests`：890 passed
- [x] `scripts/verify.ps1`：VERIFY OK（F821 / venv 依赖 / 无混合行尾）
- [x] `scripts/health_report.py`：无新增警告（auto 卡不被误判缺 Key）
- [x] 装配实测：`primary=auto`、`chain=paddle-cloud→mineru`、`doc_fb=[]`、`billing=pages`、`chunk_pages=100`
- [x] CONTEXT.md 回写（当前状态 / 引擎档位表 / 兜底链 / 文件索引 / 配置 / 坑点 73）
- [ ] GUI 人工走查：槽位显示 auto、行级下拉、批次预览文案（未做，需开界面）
- [ ] 真实云端批次端到端（未做，会消耗额度；建议先跑 1~2 本小书）
- [x] 提交（用户 2026-11-26 批准）
