# SoMark 今日额度耗尽当日熔断 - PRD

> 日期：2026-12-03　等级：M1　状态：Open（需求已由用户确认）

## Goal

SoMark 一旦返回「今日额度不足」，当日剩余时间就从模型调用链剔除（不再尝试调用），第二天自动恢复可用。

## Background

2026-12-03 11:59 批次 SoMark 返回 `code=1131 今日免费额度不足解析这篇文档`（→ `quota_error`）。当前 `core/somark_cloud.py:301-307` 只设 30 分钟冷却，到期后 `available` 又变 True，自动分发/救援链会再次调用 SoMark，白试且拖慢整批。用户要求：当日熔断、跨天自动恢复。

## Requirements

1. SoMark 收到每日额度耗尽类 `quota_error` 后，**当日剩余时间** `available=False`，自动分发/救援链不再调用它。
2. **跨天自动恢复**：日期变化后无需重启/改代码即可恢复可用。
3. 可观测：日志/事件明确"SoMark 今日额度已耗尽，今日不再调用，明日自动恢复"，不沉默跳过。
4. 其他错误口径不变：网络/服务端错误仍 60s 冷却，auth 仍永久 fatal。

## Non-Goals / 边界

- 不加额度预检端点（官方没有，也不额外花钱探测）。
- 不改 config.yaml / model_cards.json（用户 12:11 的换卡改动原样保留）。
- 不做跨进程持久化（重启后熔断清零可接受，用户场景是单进程长跑）。
- 不改 MinerU / 云知声 / PaddleOCR-VL 的额度策略。
- 不改 `lane_order`：熔断由引擎 `available=False` 自然生效。

## Acceptance Criteria

- [ ] SoMark 触发 `quota_error` 后同一天内 `engine.available is False`。
- [ ] 模拟跨天后 `engine.available is True`，无需重建对象。
- [ ] `rate_limited`/`server_error`/`network_error` 仍 60s 冷却、auth 仍永久 fatal。
- [ ] 熔断期内自动分发/救援链不调用 SoMark（现有 `available` 机制，测试验证）。
- [ ] 日志含"今日额度已耗尽/明日恢复"人话文案。
- [ ] 定向测试全绿，相关回归不退化。

## Risks & Rollback

- 风险等级：M1（跨模块行为变化，改动集中在 SoMark 引擎内部）。
- 不可逆操作：无；回滚 = revert commit。
- 边界：跨午夜依赖系统本地日期；进程重启后熔断状态丢失（可接受）。
