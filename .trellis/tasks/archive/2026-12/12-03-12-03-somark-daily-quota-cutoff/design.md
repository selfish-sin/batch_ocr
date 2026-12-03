# SoMark 今日额度耗尽当日熔断 - Design

## 架构

复用项目已验证的 MinerU 模式（`core/mineru_cloud_adapter.py:51` 的 `_seconds_until_next_local_midnight()` + `:352-363` 的 quota 分支），保持一致口径：

- `_mark_failure("quota_error")` 时：不再设 `time.time()+1800`，改为
  `self._cooldown_until = max(self._cooldown_until, time.time() + _seconds_until_next_local_midnight())`。
- 该函数算的是"到次日本地零点的秒数"，故 `available` 判定（现有 `time.time() >= _cooldown_until`）在午夜后自然变 True——**无需新增字段、无需改 `available`**，跨天自动恢复由时间戳天然成立。
- 导入：`from core.mineru_cloud_adapter import _seconds_until_next_local_midnight`（与 unisound adapter 复用 mineru 的 `_build_chunk_pdf` 同一惯例）。
- 非额度错误仍走 60s 冷却，auth 仍永久 fatal，均不变。

数据流（现有链路，无需改）：
- 自动分发 `core/auto_dispatch.py:129` `_idle_reason()` 读 `engine.available`，False → 判 `unavailable` 跳过。
- 救援链 `main._rescue_with_document_fallback` / `_try_document_chain` 同样 `available` 过滤。
- 故只需引擎 `available=False`，调用链自然剔除 SoMark。

## 契约（对外行为）

| 场景 | 现有 | 改后 |
|---|---|---|
| `quota_error` | 30 分钟后自动重试 | 当日不再调用，次日自动恢复 |
| 其他可重试错误 | 60s 冷却 | 不变 |
| auth/missing key | 永久 fatal | 不变 |
| 日志 | "冷却 1800s" | "今日额度已耗尽，今日不再调用 SoMark，明日自动恢复" |

## 数据模型

无数据库/配置 schema 变更；仅引擎实例内新增一个字符串字段。进程重启后状态清零（可接受，见 PRD 边界）。

## 可观测

在 `_mark_failure("quota_error")` 分支打一条 `logger.warning`，文案含"今日额度已耗尽，今日不再调用 SoMark，明日自动恢复"。

## 回滚形态

单文件改动（+ 测试）。出问题直接 revert commit；不改库、不改配置，无残留状态。

## 协作模式

后端单模块改动；无前后端协作、无切片。
