# MinerU 轮询换 key 丢任务与 403 误判死

## Goal

修掉 MinerU 云端解析「任务已成功却整本判失败」的链路缺陷：轮询阶段不再换 key、
不再把空响应 403 当鉴权失败永久判死、不再把 `HTTP 200 + code≠0` 当未知状态干等，
并补上恢复取回时的跨 key 归属识别。

## Background（2026-12-01 21:08 实测，Downloads 批次）

- 21:08:13《控制工程数学基础》182 页块上传完成；21:08:19 key1 `sk-VBD…` 被判死
  （`auth_error`，403 响应体为空）→ 换 key2；21:09–21:15 九次心跳全是
  `state=unknown`；21:15:36 key2 判死、21:16:01 key3 判死 → 整块 182 页报
  `HTTP 403`，`submitted_result_unknown`，停止文档级兜底；21:19 改走 somark。
- 事后只读复核（`GET /api/v4/extract-results/batch/fb5099de-…`）：
  - key1 → `code=0, state=done, full_zip_url` 有值（**任务当时已解析完成**）；
  - key2/key3 → `code=-60012 task not found or expire`；
  - 三把 key 打 `GET /api/v4/quota` 均 200（key 都有效）。
- 结论：三把 key 分属不同账号；换 key 后查的是别的账号，`_poll_batch` 只看
  `data.extract_result`、不校验 `code`，把 -60012 当成「状态未知」干等到超时；
  一次空 403 又把整池 key 判死，最坏情况把已在 CDN 上的成果丢掉。

## Requirements

### R1 轮询绑定提交 key（必须）

- 一次「提交→上传→轮询→下载」全程只用**创建该 batch 的那把 key**，轮询期间不换 key。
- `_request_upload_urls` 把实际成功的 key 一起返回（换 key 重试后也能拿到真正建任务的那把）。
- 轮询中该 key 出现 key 级错误（401 带 JSON / 额度错误）：把该 key 判死以免新任务再用它，
  但**不把本 batch 换到别的 key 继续轮询**；报错信息须带 batch id，指明「该批次归属已判死的 key，
  本进程取不回，可走恢复取回」。

### R2 `HTTP 200 + code≠0` 必须当错误（必须）

- `_poll_batch` 校验响应 `code`：非 0 立即抛 `MinerUApiError`，不再进入 `state=unknown` 干等。
- `-60012`（task not found or expire）归为 `task_not_found`，且是不可重试的永久错误
  （`_extract_chunk` 不再对它做 3 次重试）。
- `_request_upload_urls` 同样校验 `code`，错误信息里带 code/msg 便于定位。

### R3 空响应 403 不再当鉴权失败（必须）

- `classify_llm_error`：`status_code == 403` 且响应体为空 → `rate_limited`（可重试），
  不归 `auth_error`。依据：MinerU 的鉴权/额度错误会返回带 `code/msg` 的 JSON，
  空 body 的 403 是边缘/WAF 限流，实测被判死的三把 key 事后全部 200。
- 真正的 401/带 body 的 403 仍归 `auth_error` 并判死。

### R4 恢复取回跨 key 识别归属（必须）

- `fetch_submission`（重启恢复、不重复计费）先用现有 key 逐个探测该 batch，找到归属 key 再轮询。
- 全部 key 都看不到该 batch → 报 `task_not_found`，不空转。

### R5 降级原因不再为空（应该）

- `main._doc_degrade_reason` 在「云端成功但零文本、errors 为空」时给出可读原因
  （该页可能无文字/整页图），避免日志出现「已退回逐页链：」后面什么都没有。

## Acceptance Criteria

- [ ] 单测覆盖：轮询用提交 key、不随换 key 漂移；key 级错误只判死不换 key 轮询。
- [ ] 单测覆盖：`code=-60012` 立即抛 `task_not_found`，不 sleep 到超时。
- [ ] 单测覆盖：空 body 403 → `rate_limited`，带 body 的 401/403 仍 `auth_error`。
- [ ] 单测覆盖：`fetch_submission` 命中第二把 key 的 batch 能取回。
- [ ] 相关单测全绿（MinerU 客户端 + 错误分类），其余测试不回归。
- [ ] 真机复核：下一次 MinerU 出问题时，日志能直接看出「哪把 key、哪个 batch、code 是多少」。

## Out of Scope

- 不做 key 池按账号分组/余额同步；不改 GUI 卡设置。
- 不去回捞本次已完成的 CDN 结果（书已由 somark 补齐，属可选操作，单独确认）。
