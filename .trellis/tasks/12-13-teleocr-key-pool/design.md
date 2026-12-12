# 设计：TeleOCR 双账号 Key 池

## 架构与边界

照搬 MinerU 的 Key 池（`core/mineru_api.py:617-743`），保持全局单 limiter（1 QPS 串行），只改 Key 的持有/选择/故障切换，**不动切块、轮询节奏、页映射**。

### 1. Key 池解析（TeleOCRClient）

```
池来源优先级：显式 api_keys > os.getenv("TELEOCR_API_KEYS")(逗号分隔) > os.getenv(api_key_env="TELEOCR_API_KEY")(单把兼容)
self.api_keys: List[str]      # 去重、去空、保序
self._key_index = 0
self._dead_keys: set[int]     # 进程内判死的索引
self._key_lock = threading.RLock()
```

- `api_key` property：锁内返回 `api_keys[_key_index % n]`，无池返回 ""。
- `available` property：锁内 `any(i not in _dead_keys for i in range(n))`。
- `key_fingerprint` / `_fingerprint_of(idx)`：只露 `key[:8]+"…"`，绝不打印完整 Key。
- `_rotate_key(reason)`：从当前往后找活 Key，切 `_key_index`，WARN 指纹；无则 False。
- `_mark_key_dead(error_type, key=None)`：按**实际失败的 Key**（`key in api_keys` 时用它，否则当前）定位索引加入 `_dead_keys`，再 rotate；返回池里是否还有活 Key。

### 2. Key 绑定 Pull（关键契约）

- `submit()`：`self._headers()` 用的是**调用瞬间** `api_key`；拿到 requestId 后记 `self._owner_keys[request_id] = used_key`（`_headers()` 返回 header 时同时把本次 Key 记下来，或在 submit 内先取 `key = self.api_key` 再显式传 header）。
- `query(request_id)` / `wait_async(request_id)`：用 `_owner_keys.get(request_id) or self.api_key` 构造 header——**任务属于提交账号，换 Key 查不到**。
- `recover_document_submission(requestId)`：进程重启后 `_owner_keys` 为空 → 回退第一把并 WARN（恢复是旁路补偿，不判死 Key）。

实现细节：`_post(url, payload, what)` / `_get(request_id, what)` 现都内部调 `self._headers()`。改为 `_headers(key: str | None = None)` 显式接收；`submit` 取一次 `key=self.api_key` 贯穿 POST，`wait_async/query` 用 owner key。`_owner_keys` 用普通 dict + 同一个 `_key_lock` 保护。

### 3. 故障切换位置

- Client 层：`_post`/`_get` raise `TeleOCRError` 后**不自动切 Key**（切换要按调用场景区分，且 engine 需要知道是否全池耗尽）。改由 Engine 层在捕获错误时调用 `client._mark_key_dead(etype, key)`。
- **只在真正提交/查询用过的 Key 上传错**：`_parse_one` 把本次 `used_key` 随结果/异常带回给 engine。
- `auth_error` / `quota_error` → key 级故障：判死该 Key + 切下一把；`rate_limited`/`timeout`/`server_error`/`network_error` → **不切 Key**（服务端问题换 Key 无意义，还可能白烧另一家额度）。

### 4. 引擎级冷却解耦（关键）

现状 `TeleOCRParseEngine._mark_failure(etype)`：`auth_error`→fatal、`quota_error`→次日零点冷却。这会阻止切换。改为：

- Engine 的 `_mark_failure(etype, key, key_switched: bool)`：
  - 若 `key_switched=True`（池内还有活 Key，已切走）：**不设 fatal / 不设引擎冷却**，只记一条 WARN usage；让 `ocr_document` 的后续块用新 Key 继续。
  - 若 `key_switched=False`（全池耗尽）：按原逻辑 fatal/auth 或 quota 冷却到次日零点/`cooldown`。
- `ocr_document` 的 `except TeleOCRError` 分支：调用 client 的 `_mark_key_dead` 拿到 `key_switched`，据此调 `_mark_failure`；对 `auth_error/quota_error` 且 `key_switched=True` 时**不要 break 后续块**（原逻辑 break，会浪费新 Key）。当前已失败的块照记 errors（诚实、不静默）。
- `available` property 改为同时看 `client.available`（池里还有活 Key）与自身 fatal/cooldown。

### 5. 工厂与映射

- `core/extra_engines.py`：读 `TELEOCR_API_KEYS`（逗号分隔）→ list；空则读 `TELEOCR_API_KEY` 单把；把 `api_keys=pool` + `api_key_env=env_name` 传给 `TeleOCRParseEngine`。兼容老配置只设单把的情况。
- `core/engine_lanes.py:821`：`"teleocr-parse": ("TELEOCR_API_KEYS", "TELEOCR_API_KEY")`（元组按顺序取第一个非空，与 MinerU 一致）。
- `gui.py:7700` `_ENV_KEY_FOR_CARD`：同上元组；GUI 改 Key 时若池变量存在，写进池第一位（照搬 MinerU `gui.py:7675-7681` 的 `_set_env` join 逻辑——否则界面改的 Key 被池覆盖不生效）。
- `scripts/health_report.py:668 _CARD_KEY_ENVS`：同上元组。

### 6. Key 落盘

- 两把明文 Key 只写 `.env`（gitignore）：`TELEOCR_API_KEYS=<key1>,<key2>`。由主会话在用户确认后写入；代码/卡片/测试全用假 Key（`k1`/`k2`）。

## 兼容性与回滚

- 单 Key 用户：`TELEOCR_API_KEY` 单把仍工作（池退化为 1 把），行为与 12-13 版本一致。
- 回滚：删 `.env` 的 `TELEOCR_API_KEYS`、保留单把即可；代码改动纯新增/参数兼容，不影响其它引擎。
- 不改 GUI 卡片结构（卡片 `api_key` 仍空串 + `api_key_env` 指向单把 env；池走 env 变量，不进卡片）。

## 权衡

- **不并行提速**：官方未承诺 QPS 叠加，单 limiter 串行不会触怒任何一家限流；两把 Key 的价值在额度与容灾。
- **恢复回退第一把**：进程重启无法知道 requestId 归属哪把 Key（没落库），回退第一把是保守选择；若第一把已死则恢复失败并 WARN，不误判死 Key。
- **当前块失败不重试**：Key 级故障发生时当前块可能已部分提交，重试有重复计费风险；诚实记 error、让后续块用新 Key，是符合项目"宁可少换一家也不重复上传"的口径。

## 验证

- 单测：池解析优先级/逗号拆分/去重、_rotate_key/_mark_key_dead、owner_key 绑定（submit A → query A）、全池耗尽冷却、key_switched 时不 break 后续块、指纹脱敏、兼容单把。
- 全量 pytest 保持绿。
- `git diff`/全仓跟踪文件 `sk-` 扫描为空；`.env` 不进 git。
