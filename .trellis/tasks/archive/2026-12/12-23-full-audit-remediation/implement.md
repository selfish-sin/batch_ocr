# 全项目审查漏洞分批修复 - Implementation Plan

- [x] 批次 A：P0-1～4 → 定向测试 213 passed → `5d5de79`
- [x] 批次 B：P1 安全与边界 → 定向测试 154 passed → `b956644`
- [x] 批次 C：P2 错误语义与契约漂移 → 定向测试 165 passed → `0f1fce2`
- [x] 终点大审查（独立 trellis-check 两轮）：修复 sink 锁外读取、共享内层实例 sink 串号、single_instance 静默退出、IPv6 Host、TOCTOU、无消费方 stop_error_types、_BUILD_FAILURES 竞态 → `822cf7e`；全量 1428 passed + 1 skipped（symlink 权限）、核心 import OK、无明文 Key、无删跟踪文件、CONTEXT 回写与归档提交。

## 关键文件

`core/paddleocr_vl_cloud.py`, `core/ocr_router.py`, `core/ocr_chains.py`, `core/teleocr_cloud.py`, `core/mineru_api.py`, `core/somark_cloud.py`, `core/unisound_async_adapter.py`, `core/auto_dispatch.py`, `core/task_errors.py`, `core/single_instance.py`, `core/engine_lanes.py`, `core/extra_engines.py`, `core/output_identity.py`, `main.py`, `server.py`, `start.ps1`, `gui.py`, `CONTEXT.md`, `scripts/cleanup_scan.py`, `tests/`
