# TeleOCR 双账号 Key 池（额度叠加 + 故障切换）

## Goal

把 TeleOCR-Parse 从单 Key 改成双账号 Key 池：两把 Key 串行轮换把免费额度从 5000 页叠加到约 10000 页；一把额度耗尽/失效时自动隔离并切到另一把，避免整本失败。**保持全局 1 QPS 串行，不改并发模型**（用户 2026-12-13 确认）。

## Background / Confirmed Facts

- 现有实现（12-13-teleocr-provider）单 Key：`TeleOCRClient(api_key)` 持有 `self.api_key`，`_headers()` 用它发 POST/GET；`TeleOCRParseEngine(api_key_env="TELEOCR_API_KEY")`，`_mark_failure` 把 `auth_error` 判 fatal、`quota_error` 冷却到次日零点。
- **Pull 模式必须 Key 绑定**：`submit()` 用某把 Key 建任务，`wait_async(requestId)` 必须用**同一把**查询（任务属于提交账号）。MinerU 池已有 `owner_key` 范式（`mineru_api.py:1223` `key = owner_key or self.api_key`），照搬。
- MinerU Key 池范式（`mineru_api.py:617-743`）：`api_keys` 显式 > `MINERU_API_KEYS`(逗号分隔) > `MINERU_API_KEY`(单把兼容)；`_key_index`/`_dead_keys`/`_key_lock`(RLock)/`_rotate_key`/`_mark_key_dead`；**只在 key 级故障(auth_error/quota_error)切换**，服务端停摆(pending/timeout)不换 Key。
- 官方查证（2026-12-13）：MaaS 文档写「额度按账号、QPS 按应用」，**未承诺跨账号 1 QPS 可叠加** → 采纳保守方案：全局单 limiter 串行，两把 Key 共享一把锁。
- `.env` 现状：**无任何 TELEOCR 键**（用户尚未放 Key）。两把明文 Key 由用户提供，**只写入 `.env`（gitignore）**，绝不进任何 git 跟踪文件；代码里只有 env 变量名。
- 工作树干净，无未提交改动（上一个任务已全部提交归档）。

## Requirements

- R1 `TeleOCRClient` 支持 Key 池：`api_keys` 显式 > `TELEOCR_API_KEYS`(逗号分隔) > `TELEOCR_API_KEY`(单把兼容)；暴露 `api_key`(当前把)、`available`(池里有活 Key)、`key_fingerprint`(只露前缀)。
- R2 **Key 绑定 Pull**：`submit()` 记住本次用的 Key（`owner_key`），`query`/`wait_async` 用该 Key；`recover_document_submission(requestId)` 同样按绑定的 Key 查询（重启后若无法归属，回退第一把并告警）。
- R3 池内故障切换：`_rotate_key`/`_mark_key_dead` 带 RLock；仅在 `auth_error`/`quota_error` 时把**具体失败的那把**判死并切下一把（并发下按实际用的 Key 判，不用当前索引猜）；`rate_limited`/`timeout`/`server_error` 不切 Key。
- R4 **引擎级冷却与 Key 级切换解耦**（关键）：`TeleOCRParseEngine._mark_failure` 收到 key 级故障但池里还有活 Key 时，**不**把整个引擎判死/冷却到次日零点（否则切不了第二把）；只有**全池耗尽**才走原来的 fatal/quota 冷却。请求已提交后遇 key 故障：当前块照记 error（诚实），后续块用新 Key 继续。
- R5 工厂 `extra_engines.py`：从 `TELEOCR_API_KEYS`(池) 读，回退 `TELEOCR_API_KEY`(单把)；把池传给引擎/客户端。
- R6 映射同步：`engine_lanes._AUTO_CARD_KEY_ENV`、`gui._ENV_KEY_FOR_CARD`、`scripts/health_report._CARD_KEY_ENVS` 三处把 `teleocr-parse` 的键改为 `("TELEOCR_API_KEYS", "TELEOCR_API_KEY")` 池优先（GUI 改 Key 时写池第一位，照搬 MinerU 做法）。
- R7 单测：池优先级、逗号拆分、故障切换、全池耗尽冷却、owner_key 绑定（轮询用提交 Key）、key 指纹脱敏、单把兼容、与既有 32 例不回归。

## Acceptance Criteria

- [ ] AC1 单测覆盖 R1–R7，`python -m pytest tests/test_teleocr_cloud.py -q` 绿。
- [ ] AC2 全量 `pytest` 绿（基线 1358 passed）。
- [ ] AC3 Key 红线：两把 Key 只出现在 `.env`；`git diff`/全仓跟踪文件 `sk-` 扫描为空；卡片 `api_key=""`。
- [ ] AC4 行为：模拟第一把 `quota_error` → 自动切第二把且引擎仍 `available=True`；第二把也 `quota_error` → 引擎冷却到次日零点。
- [ ] AC5 owner_key：submit 用 Key A、wait_async 仍用 Key A（即便期间 `_key_index` 被别的调用推进）。
- [ ] AC6 三处 Key 映射一致（engine_lanes/gui/health_report），GUI 探测与体检能识别池变量。
- [ ] AC7 CONTEXT.md 同步（Key 池口径、`TELEOCR_API_KEYS` 变量）。

## Out of Scope

- 不改并发模型、不引入 2 QPS 并行（官方未承诺跨账号 QPS 叠加，用户选保守方案）。
- 不做额度看板/余额可视化。
- 不写明文 Key 进任何跟踪文件；不动其它引擎的 Key 逻辑。

## Technical Notes

- 模板：`core/mineru_api.py:617-743`（池）、`:1125/:1223`（owner_key 按 Key 判死）。
- 当前实现锚点：`core/teleocr_cloud.py:215-342`（client）、`:354-401`（engine init/_mark_failure）、`core/extra_engines.py:224-250`（工厂）、`core/engine_lanes.py:821`、`gui.py:7700`、`scripts/health_report.py:668`。
