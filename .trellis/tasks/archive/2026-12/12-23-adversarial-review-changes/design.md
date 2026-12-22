# 改动对抗式深查 - 设计

## 范围界定

基线 `4714f8d`，目标 `HEAD`（审查起点 `e8f36a5` 及其前 6 个提交：`e83a534`、`9661df6`、`5d5de79`、`b956644`、`0f1fce2`、`822cf7e`、`e8f36a5`；本轮复查后追加修复提交 `5aae44f`、`94d9b60`、`6098b2a`、`d05fb16`、`b2eb5ac`、`a7b990c`、`6852364`）。

## 审查切片

按"对抗视角"切 5 个切片，顺序执行；每片产出结论（缺陷 / 通过 / 取舍记录），发现缺陷即修并单独 commit：

1. **S1 并发与账本**：`core/paddleocr_vl_cloud.py`、`core/mineru_api.py`、`core/somark_cloud.py`、`core/teleocr_cloud.py`、`core/unisound_async_adapter.py`、`core/auto_dispatch.py`、`main.py` sink 注入与异常收口、`core/extra_engines.py`、`core/output_identity.py`。
2. **S2 安全边界与进程**：`server.py`（Host/参数/路径/看门狗/租约）、`gui.py`、`start.ps1`、`core/single_instance.py`。
3. **S3 路由与错误语义**：`core/ocr_router.py`、`core/ocr_chains.py`、`core/task_errors.py`、`core/engine_lanes.py`、`core/database.py`（`api_stalled_jobs`）。
4. **S4 测试有效性与静态检查**：12 个测试文件的新增用例逐条核对；`ruff check` 改动文件。
5. **S5 口径与收尾回归**：`CONTEXT.md` 对照代码核对；`scripts/cleanup_scan.py`；全量 pytest；独立 `trellis-check` 复核；归档与 CONTEXT 回写。

## 修复原则

- 只修"可证实缺陷"：能给出复现路径/反例（并发时序、边界输入、契约字段消费）才改；纯风格不动。
- 不推翻已记录的设计取舍（API 无 token 零破坏口径、异常收口 unknown 防双倍计费、Host 白名单含 testserver、icacls 失败仅 warn、symlink 测试 skip）。
- 优先零 schema 变更；新增测试必须断言到修复行为而非只跑通。
- 修复后先定向 pytest，再全量 `pytest -q tests/` + `ruff`，最后独立复核。

## 回滚

全部为小范围定向修复，单 commit 可 `git revert`；不动数据库 schema、不动 `model_cards.json`。
