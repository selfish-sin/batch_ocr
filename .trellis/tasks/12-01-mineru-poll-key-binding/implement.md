# Implement — MinerU key 归属与轮询健壮性

> 顺序：先错误分类，再客户端 key 归属，再恢复取回，最后日志兜底。
> 每个阶段一个 commit；`.env` 永不入库。

## 阶段 1：空 body 403 归因

- [x] 1.1 `core/generation/providers.py::classify_llm_error`：`403 + 空 body`
      → `rate_limited`（放在 `401/403 → auth_error` 之前）。
- [x] 1.2 `tests/generation/test_providers.py` 补用例：空 403 → rate_limited、
      带 body 403 / 401 → auth_error、200 不受影响。

## 阶段 2：轮询绑定提交 key + code 校验

- [x] 2.1 `_request_upload_urls` 返回 `(batch_id, url, key_used)`；递归换 key 后也返回真实 key。
- [x] 2.2 `_submit_and_fetch` 把 `key_used` 传给 `_poll_batch(owner_key=...)`。
- [x] 2.3 `_poll_batch`：`owner_key` 固定轮询；key 级错误时判死该 key、不换 key 轮询、
      抛错带 batch id 与 key 指纹；未传 `owner_key` 保持旧行为。
- [x] 2.4 `_poll_batch` / `_request_upload_urls` 校验 `code`：`-60012` → `task_not_found`，
      其它非 0 → `invalid_response`（带 code/msg）。
- [x] 2.5 `_extract_chunk` 永久错误元组加 `task_not_found`。
- [x] 2.6 `tests/test_mineru_api.py` 补用例：固定 key、key 级错误不换 key、
      code=-60012 快速失败、旧调用（无 owner_key）行为不变。

## 阶段 3：恢复取回跨 key 探测

- [x] 3.1 `_resolve_batch_key(batch_id)`：按池顺序探测，跳过已判死；命中返回 key，
      全不命中抛 `task_not_found`。
- [x] 3.2 `fetch_submission` 用归属 key 轮询。
- [x] 3.3 单测：第一把 -60012、第二把 done → 用第二把取回。

## 阶段 4：日志兜底

- [x] 4.1 `main._doc_degrade_reason`：errors 与 `res.error` 都空时给出可读原因。
- [x] 4.2 复核 `rg "整本云端解析未出结果"` 相关测试不回归。

## 验证结果（2026-12-01）

- `python -m pytest tests/test_mineru_api.py tests/generation/test_providers.py tests/test_submission_ledger.py -q` → 134 passed
- `python -m pytest tests/ -q` → 1141 passed, 63 subtests passed
- 真机复核（下一次 MinerU 故障时）仍需现场观察，未验。

## 验证

```bash
python -m pytest tests/test_mineru_api.py tests/generation/test_providers.py -q
python -m pytest tests/ -q          # 全量回归（耗时可接受时才跑）
python scripts/health_report.py     # 只读自检
```

- 真机复核（下一次 MinerU 故障时）：日志应出现「code=…」「batch …」「key 指纹」，
  且不再有「state=unknown 干等 7 分钟」。
