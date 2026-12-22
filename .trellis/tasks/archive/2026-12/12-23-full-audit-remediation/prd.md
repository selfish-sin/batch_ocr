# 全项目审查漏洞分批修复 - PRD

## Goal

对 2026-12-22 深度审查确认的全部漏洞与契约漂移做分批修复，每批一个逻辑单元、定向验证后当场 commit；不改动磁盘缓存/产物（本轮用户选择只修漏洞）。

## 范围（四批）

1. **批次 A｜P0-1～4 账本与质量门**
   - A1 PaddleOCR-VL `quota_error` 次日零点冷却（对齐 TeleOCR/SoMark）。
   - A2 `ocr_fallback_only` 透传 `image` 到 `_gate_text_quality`，恢复带图截断门。
   - A3 `ocr_chains` 白名单补 `teleocr-parse`、enabled 键补 `teleocr/unisound/xf`、`_CARD_ENGINE_IDS` 补映射。
   - A4 修复 `submission_sink` 实例属性跨书串 `file_id`（改 per-call 注入/局部化），以及 `ocr_document` 异常穿出时已预留 `unknown` 行无人收口导致永久占位。
2. **批次 B｜P1 安全与边界（零破坏口径）**
   - B1 `start.ps1` 只清理自身启动的 GUI 进程，去掉全局 `mineru-api` / 8000 端口强杀。
   - B2 `server.py` 加 `Host` 校验、`JobCreate` 参数上下界、`input_path` / 结果路径边界、错误响应不回显内部异常字符串；不加 token（零破坏）。
   - B3 `core/single_instance.py` 互斥体创建失败改为 fail-closed，命名加用户 SID/目录哈希。
   - B4 `core/engine_lanes.py` 自建卡 Key 映射 `auto_card_ready` 不误放行；`core/extra_engines.py` 构造异常汇总供体检消费。
   - B5 `gui.py` 进程树强杀前 `poll()` 复核、`_write_env` 校验 Key 不含换行并收紧 ACL；`core/output_identity.py` 全局集合加锁与 `.get()`。
3. **批次 C｜P2 错误语义、状态机与契约漂移**
   - C1 `core/ocr_router.py` 保留真实 `error_type`、用独立字段表达 `document_fallback_needed`；`core/auto_dispatch.py` 部分成功也提升永久 `error_type` 止损。
   - C2 `core/task_errors.py` 限流模式优先于额度词，避免把 429 误判次日零点长冷却。
   - C3 `server.py` `running` 转换纳入 `try`、终态更新兜底、Future done-callback 记录未捕获异常、同 generation 看门狗收口悬挂 job。
   - C4 `CONTEXT.md` 结构层与默认池/账号闸门口径同步；`core/ocr_router.py` 截断门注释修正；`scripts/cleanup_scan.py` 日志分类改为白名单避免误判。

## Constraints

- 严守 `Database._exec` 单写口、schema 变更须 `_migrate_tables`（优先零 schema 变更）。
- 每次提交前 `git diff model_cards.json | grep 'sk-...'` 复检，无明文 Key。
- 删除只走回收站；本轮用户选择**不删任何文件**。
- 不 push（需用户显式批准）。
- 每批完成后做定向验证 + 自查，全部完成后做端到端全量回归。

## Acceptance Criteria

- [ ] 四批各自独立 commit，格式 `<type>(<scope>): <desc>`。
- [ ] 每批定向 pytest 全绿；最终 `pytest -q tests/` 与核心模块 import 通过。
- [ ] 审查清单中 P0-1～4、P1、P2 全部条目有代码修复或明确记录的设计取舍。
- [ ] `git status` 干净、`git diff --diff-filter=D HEAD` 为空、无明文 Key。
