# Implement — PaddleOCR-VL 1.8 升级

## 顺序清单

1. 源码核心：`core/engine_lanes.py` 增 `LEGACY_CARD_IDS`/`canonical_card_id`，升级白名单与入口归一化；`core/paddleocr_vl_cloud.py` 改 `DEFAULT_MODEL`。
2. 链路与工厂：`core/ocr_chains.py`、`core/extra_engines.py`、`main.py` 升级并兼容旧 ID。
3. GUI 与体检：`gui.py`、`scripts/health_report.py` 升级并兼容旧 ID。
4. 配置与卡片：`config.yaml`、`model_cards.json`（仅本任务 hunk，保留用户未提交的 opencsg 删除改动）。
5. 测试：全量把现行夹具升到 1.8，并补旧 ID 兼容回归测试。
6. 文档与验收：刷新 CONTEXT.md 当前状态与引擎档位表；跑 `pytest tests/`、`scripts/health_report.py`、定向 alias 检查；按逻辑单元提交（不 push）。

## 验证命令

```bash
python -m pytest tests/ -q
python scripts/health_report.py
```

## 回滚点

- 每个逻辑单元一个 commit；回退只需 `git revert` 对应提交，旧 ID 兼容表使回退后 1.6 配置仍可运行。
- 不动 DB schema、不动账本结构、不删文件。
