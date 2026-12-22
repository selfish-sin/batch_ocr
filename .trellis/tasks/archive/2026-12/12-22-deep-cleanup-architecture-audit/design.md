# 全项目深度清洁与代码架构漏洞审查 - Design

## 清洁判定设计

`scripts/cleanup_scan.py` 的 A 级规则存在口径缺陷：`p.suffix == ".log"` 一律判 A（41 项 / 0.21 MB），与 `cleanup-policy.md`「判定靠证据，不靠命名」冲突——`output/ocr_work/` 下 39 个日志是用户 OCR 工作过程留档，mtime 到 12-09。因此本次执行采用**收窄白名单**：

- 仅清 A 级中 `字节码缓存`（`__pycache__/` 与 `*.pyc`，81 项 / 2.58 MB）：自动重建、无业务内容。
- 将 41 个 `.log` 与全部 798 项 B 级一并归入「待确认清单」，不自决。

四道闸门执行顺序：
1. 跟踪闸：逐文件 `git ls-files`，命中即 C。
2. 引用闸：对照 `cleanup_scan.PROTECTED_PREFIXES` / `PROTECTED_OUTPUT_SUBDIRS` 与代码中的路径拼接。
3. 活跃闸：确认无 python/pythonw 进程；检查 mtime（`output/batch_ocr.db` 为今日活跃，禁动）。
4. 可恢复闸：只调用 `mavis-trash.cmd`，事后核验 `git diff --diff-filter=D HEAD` 为空 + 核心模块 import。

## B 级分类口径

按「证据」把 798 项 / 5103.8 MB 分为四类，输出给用户决策：
- **正式资产（禁动）**：`output/batch_ocr.db` 1.4GB（今日活跃库）、`output/.search/index.db` 1.38GB（FTS 索引，可重建但属正式资产）、`.env` 与 `.env.bak_20261125_115604`（含明文旧 Key，需用户决定是否轮换/移出）、`.gui_history.json`、`.vscode/`、`.arts/`、`.security/`、`skills/`。
- **历史 DB 备份（需用户定夺）**：`output/batch_ocr.db.backup_before_orphan_cleanup_20261204_193648` 1.18GB、`output/batch_ocr.backup_before_latex_backfill.db` 1.11GB 及 shm/wal。两份合计 2.29GB，是磁盘大头，但属可回查快照，不自行判定过期。
- **可重建缓存/解压残留**：`.archify/archify-3.3.5-extract` 511 项 / 22.5MB、`.archify/archify-3.3.5.zip` 5.6MB、`.codeartsdoer/.codebase` 2.2MB、`.codeartsdoer/temp` 5.2MB、`.pytest_cache`、`.ruff_cache`。
- **工作/实验产物**：`output/ocr_work` 192 项 / 27.7MB、`output/_probe_pandoc` 4 项 / 10MB、`output/_phase_b` 7 项 / 6.6MB、`.archify/section-fix-experiment-20261208` 等、`output/_audit_pages`、`output/_phase_*` 检查脚本与 json。

## 审查设计

三个独立只读域并行审查，再由主 agent 逐条核验高危项（对照代码上下文与注释，排除有意设计）：
1. 安全与 API 边界（server.py / start.ps1 / gui.py / 密钥 / 子进程）。
2. 并发与事务账本（database.py / account_gate.py / engine_lanes.py / auto_dispatch.py / server.py / 云适配器）。
3. 错误语义与契约漂移（task_errors.py / ocr_chains.py / ocr_router.py / generation / config / CONTEXT.md）。

统一输出字段：`路径:行号`、触发条件、实际影响、建议修法、置信度（高/中/低）。交付为审查建议清单，不修改业务代码。

## 回滚形态

清洁仅走 Windows 回收站，可按路径逐个还原；规划工件以单个 commit 落盘。
