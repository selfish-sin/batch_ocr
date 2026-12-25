# OCR 引擎准入与基础规范（OCR Engine Onboarding Spec）

> 何时读：**新增、重构、接入任何 OCR 引擎**（云端文档级异步、云端逐页同步、本地常驻服务、本地进程内），或评审新适配器 PR 前**必读**。
> 目的：杜绝「修好 MinerU，后续接入的 4 家继续踩同一批坑」（无账号闸门、无排队止损、无 Session 复用、页号错位、账本漏预留、把限时额度误判永久鉴权失败、没探针就打 `layout_parsing` 等历史反复事故）。

---

## 1. 准入条件（写代码前必须满足）

任何新引擎进入本仓库前，必须先完成以下 4 项事实核查（**禁止凭猜或只看营销页写适配器**）：

| # | 核查项 | 必须查清的内容 | 反例（曾踩过的坑） |
|---|--------|----------------|-------------------|
| 1 | **协议与接口契约** | 真实 Base URL（是否带 `/v1`、多域名差异）、模型 ID（权益名 vs API model）、是否需要关闭 HTML 转义、同步还是异步 Pull、返回格式（JSON 树 / JSONL / ZIP / MD）、**块内页码是 0 基还是 1 基**、单文件页数与字节上限（含 Base64 膨胀） | 云知声 `U2-OCR` ≠ API model、`somark.ai` vs `.cn` 返回 1107、TeleOCR 默认 `html_escape=True` 吐字面量 `&lt;table&gt;`、SoMark/TeleOCR 0 基页号直接当原书页错位一整本 |
| 2 | **零额度 / 极小样本实测** | 至少做 1 次真实鉴权探针 + 1 页真实 PDF 端到端解析，留存脱敏响应结构。**硬判据：`/v1/models` 通过 ≠ 有权限；HTTP 200 ≠ 成功（必须检查业务 `code` 且正文非空可解析）** | 云知声 `/v1/models` 不列 `u2-ocr` 但实际已开通；MinerU HTTP 200 + `code=-60012` 被当 `state=unknown` 干等；推理模型 200 但正文全空 |
| 3 | **计费与限流模型** | 计费单位（按份文件 / 按页 / 按 token）、官方硬限流（QPS / 并发 / RPM）、免费额度周期（自然日重置 / 5 小时滑窗 / 总量包）与重置机制 | 把 MinerU「按文件计费」误报成「按页」；把云知声 `100110`（5 小时上限）按 HTTP 403 误判永久 `auth_error` |
| 4 | **错误码全量归类表** | 明确区分：① Key/账号失效；② 模型未开通；③ 日额度耗尽 vs 限时配额；④ 429/5xx/排队；⑤ 内容审核/非法输入；⑥ 业务「任务不存在」 | 未知错误码落入默认分支导致零冷却反复白试，或把可重试的空 403 判死整池 Key |

### 准入红线（触碰任一条禁止合并）
- **禁止**把没有适配器的卡片放进默认自动分发池 `lane_order` 或 `AUTO_POOL_ORDER`；
- **禁止**在未实现探针时把卡片协议兜底为 `layout_parsing`（判不出必须返回 `unknown`）；
- **禁止**把 API Key 写入 `model_cards.json`、`config.yaml`、测试文件、git 或日志（只读 `.env`，日志只打印 `key[:8] + "…"` 指纹）；
- **禁止**新引擎默认直接进 `config.yaml -> auto_dispatch.lane_order`——必须先「手动选卡 + 真实跑通小样本」，再由用户确认是否加入自动分发池。

---

## 2. 引擎接口与能力声明契约

所有引擎（无论云端还是本地）必须遵守统一接口契约：

| 属性 / 方法 | 要求 |
|-------------|------|
| `engine_id: str` | 全局唯一小写标识（如 `"mineru"`、`"somark"`、`"paddleocr-vl"`、`"unisound"`、`"teleocr-parse"`、`"xiaomi"`、`"rapid"`），用于落库、记账、账本与日志 |
| `document_level: bool` | 整文档/块 PDF 上传返回按页文本 → `True`；单图逐页 → `False` |
| `per_page_supported: bool` | **文档级引擎必须显式声明 `False`**（路由不靠 `document_level` 推断）；`ocr_image()` 仅作占位快速返回 `internal_error` |
| `requires_single_worker: bool` | 需串行化调度（云端文档级 / 本地 llama-server）时为 `True` |
| `billing: str` | `"files"`（按提交份数）/ `"pages"`（按页）/ `"tokens"`（按 token） |
| `available -> bool` | **必须是 `@property`，不是方法**；只检查 Key、`_fatal_error`、冷却到期与轻量健康状态，**绝不得触发模型加载或网络上传** |
| `take_usage() -> list[dict]` | 线程安全、**原子排空**并返回自上次以来累积的调用明细；必须带 `_thread_id`（`BaseCloudDocumentEngine._push_usage` 已自动附加） |
| `render_dpi: int` | 允许外部 `_inject_card_precision` 注入覆盖（0/缺失 = 用引擎默认） |
| `close() -> None` | 释放 HTTP `Session` / 子进程 / 文件句柄 |

### 错误返回约定
- 不允许裸抛业务异常给 router，一律返回带 `error_type` 的 dict，或在适配器边界捕获转为 `{"ok": False, "pages": {}, "errors": {pn: "<error_type>: <msg>"}, "error_type": ...}`。
- 判断错误类型一律取 `split(":", 1)[0].strip()`（错误消息本身可能含冒号）。
- 已知标准 `error_type` 白名单见 `.trellis/spec/backend/error-handling.md`。

---

## 3. 云端文档级引擎九大强制基础规范

**硬规则：所有云端文档级引擎必须继承 `core/cloud_doc_base.py::BaseCloudDocumentEngine`（已混入 `ThreadLocalSinkMixin`），禁止再复制粘贴一套独立状态机。**

1. **账号级在飞闸门（`account_gate`）**
   - 必须通过 `self._hold_account(label)`（底层 `core.account_gate.hold_account(engine_id, account, max_inflight)`）包住 **提交 → 轮询 → 下载** 全程；
   - `max_inflight` 必须接受 `core/extra_engines.py` 透传的 `cloud_inflight`（对应界面「同时上传」）；
   - 重试退避 `sleep()` 必须放在闸门**外**，避免把同账号其他任务一起堵死。
2. **限流器（`RateLimiter`）**
   - 必须持有 `RateLimiter(qpm=..., max_concurrent=...)`；官方有硬 QPS 限制（如 TeleOCR 1 QPS）时，**提交与轮询必须共用同一把 limiter**，且不许由卡片任意放宽硬上限。
3. **排队硬止损（`pending_abort_sec`）与取消探针（`cancel_check`）**
   - 若远端状态机明确区分 `pending/queued/waiting` 与 `running`，轮询循环必须使用 `core/cloud_doc_base.py::PendingAbortTracker`，连续排队超阈值（默认 `300s`，`<=0` 关闭）立即抛 `timeout` 交兜底，**禁止硬等满 `task_timeout`**；
   - 若远端仅返回布尔完成态（如 TeleOCR `flag=False`），不得把正常处理中误判成排队强行中止；
   - 每次轮询必须检查 `cancel_check`，命中抛出 `error_type="cancelled"`（不计冷却、不判死）。
4. **HTTP `Session` 复用与显式关闭**
   - 客户端必须使用 `requests.Session()`（且 `trust_env = False` + 显式禁用环境代理），并提供 `close()`；禁止在轮询/下载循环里裸调 `requests.get/post` 泄露连接与反复 TLS 握手；
   - 图片下载必须落到内容寻址 `<assets_dir>/images/<sha256>.<ext>`，通过魔数校验 `_looks_like_image` 后原子替换（`.part` → `os.replace`）。
5. **页数 + 体积双重自适应切块**
   - 既按 `chunk_pages` 切块，又在上传前检查导出 PDF（或 Base64 编码后）字节数是否超过服务端上限；
   - 超限必须按页二分重切（复用 `BaseCloudDocumentEngine._split_oversized_pdf`），**两侧独立 `try` 不连坐**；单页仍超限诚实报 `bad_request` 交本地链。
6. **页号映射与结构完整性校验**
   - 严格区分块内 0 基（`chunk_pages[idx]`）与 1 基（`chunk_pages[idx - 1]`）；
   - 越界页码、全块无页码、业务 `code != 0` 必须显式报错，**禁止 `or 0` 静默塌陷到第 0 页造成整书错位**；
   - 嵌套版面树（如云知声）必须递归提取内层页码并用节点 ID 去重，且避免重复拼接 `sentenceList`。
7. **提交账本门禁、并发隔离与恢复**
   - `submission_ids` 与 `submission_records` **必须是 `ocr_document()` 内的 per-call 局部变量**，禁止挂成实例属性；
   - **发 POST 之前**必须调用 `self._reserve_chunk(chunk_pages)` 原子预留：账本失败返回 `ledger_error` **禁止上传**；部分页冲突调用 `self._abandon_submission(rec)` 后整块跳过并记 `submission_pending`；
   - 内层重提产生新远端任务时，必须分配新 `ledger_key`（如 `#r{attempts}`），禁止覆写前次 `submission_id`；
   - 确定性提交失败（`bad_request` / `auth_error` / `quota_error` 等）写入 `rec["error_type"]` 让上层收口 `lost` 释放预留；无 ID 瞬时失败保留 `unknown`；同步无任务 ID 的结果标 `rec["final"] = True`；
   - 必须实现 `recover_document_submission(submission_id, page_nums, assets_dir=None)`，按**完整块页序**恢复且**失败不得调用 `_mark_failure`**（旁路补偿不得打死引擎）。
8. **三层错误语义与冷却策略**
   - 页面属性（`sensitive_content` / `low_quality` / `empty_result`）：不计熔断、不重试；
   - 瞬时故障（`rate_limited` / `server_error` / `network_error` / `timeout` / `endpoint_error`）：短期冷却或指数退避；轮询期服务端失败文本统一走 `core/task_errors.py::classify_task_failure`；
   - 账号/额度级：`auth_error` / `missing_api_key` / `model_permission` 置 `_fatal_error`；**自然日额度耗尽** `quota_error` 冷却到**次日本地零点**（`seconds_until_next_local_midnight()`）；**限时滑窗配额**（如 5h 上限）用 `quota_cooldown_sec` 冷却而非永久判死；**空 body 403 不判死 Key**；
   - 多 Key 池必须实现 `owner_key` 绑定（轮询钉住提交账号 Key），只按「实际失败那把」判死，全池冷却到期后 `revive_dead_keys()` 放行。
9. **用量记账与质量门对齐**
   - `_push_usage()` 记录真实 `elapsed_sec`、`batch_pages`、`chunks`（真实计费份数）、`ok_pages`、`error_pages`；引擎不可用时记 `chunks: 0`（未发请求不算消耗）；
   - 返回文本统一由主流程 `assess_ocr_quality()` 把关（`replacement_char`、`control_char`、`model_reasoning_leak`、`repetition_loop`、`repeated_char`——后者已排除目录点引线）。

---

## 4. 逐页云端与本地引擎补充规范

### 云端逐页引擎（如 `xf-ocr`、`openai_chat` 兼容接口）
- 同样必须接入 `account_gate` 与 `RateLimiter`；
- 单页读超时默认 `60s`（避免挂死线程拖慢熔断）；
- 识别 `finish_reason=length` 与退化复读（`is_degenerate_output` → `degenerate_output`，连续 3 页触发 `book_demoted`），不得把残文或 `}}}` 垃圾当成功返回；
- 无法做文档级并行时不进入 `auto_dispatch.lane_order`（由 `core/ocr_chains.py` 标 `inert`）。

### 本地常驻服务引擎（`local_server=True`，如 `Xiaomi-OCR-0`）
- `available` 只做健康探测（带短缓存），`can_start` 检查 `auto_start` + 权重/运行时资产齐全 + 失败冷却（30s）；
- `ensure_server()` 防止重复拉起多个常驻进程，子进程跟随宿主退出不留孤儿；
- 子进程输出日志**必须有大小上限轮转**（如 10MB 滚动至 `.1`，禁止无限 `ab` 追加）；
- 推理调用必须加实例锁串行（显存与 KV cache 共享）；
- 若成功时把 `confidence` 写死固定值且无词级置信度，**必须加入 `OCREngineRouter._TRUNCATION_GATE_ENGINES`** 开启带图截断门。

### 本地进程内 / 子进程 worker 引擎（如 `RapidOCR` / 历史 `PaddleOCR`）
- 非线程安全引擎必须支持懒加载（`lazy=True`）及多线程克隆独立实例（`main._thread_local_ocr_router`）；
- 走 stdout JSON 协议的 worker 子进程必须显式传 `PYTHONUTF8=1`、`PYTHONIOENCODING=utf-8`（防 Windows GBK 解码变全页 U+FFFD）。

---

## 5. 全链路注册清单（10 处必须一次对齐）

新增一台引擎时，逐项核对，漏任一处都会导致「界面能看到但跑不起来 / 测试打错协议 / 重启丢账本」：

1. **适配器**：`core/<name>_cloud.py`（文档级继承 `BaseCloudDocumentEngine`）或 `core/<name>_adapter.py`
2. **工厂**：`core/extra_engines.py`（支持 `_card_override`，透传 `cloud_inflight` / `pending_abort_seconds` / `account`）
3. **能力与协议单源**：`core/engine_lanes.py`（`ADAPTER_CARDS`、`ADAPTER_ENGINES`、`AUTO_DOCUMENT_CARDS`、`_BUILTIN_PROTOCOLS`、`_AUTO_CARD_KEY_ENV`、主机名严格匹配判定函数——禁止子串匹配 URL）
4. **链路与恢复白名单**：`core/ocr_chains.py`（`RECOVERABLE_SUBMISSION_ENGINES`、`ENABLED_ENGINE_KEYS`；退役时进 `RETIRED_CARDS`）
5. **路由装配**：`main.py::_create_ocr_router`（`engine_map` 同时登记 `engine_id` 与 `card_id` 双键）
6. **配置**：`config.yaml`（`enabled`、`api_key_env`、`base_url`、`chunk_pages`、`max_inflight`、`pending_abort_seconds`、`task_timeout`；默认**不进** `lane_order`）
7. **卡片与环境变量模板**：`model_cards.json`（`api_key: ""`、显式 `extra.api_protocol`） + `.env.example`（只写键名模板）
8. **GUI 零额度连接测试**：`gui.py::card_probe_plan()` + `_test_<name>_card()`（无探针时返回明确提示，严禁回退 `layout_parsing`）
9. **健康自检**：跑 `python scripts/health_report.py` 确认新卡出现在「卡片协议自洽」且全部 OK
10. **文档**：更新 `CONTEXT.md` 文件索引与引擎表；若有新坑点追加至 `docs/CONTEXT_PITFALLS.md`

---

## 6. 上线验收必测矩阵

提交新引擎前至少补齐以下**全离线**单元测试（不打真实网络、不写生产 `output/`）：

- [ ] 继承自 `BaseCloudDocumentEngine`，暴露 `set_submission_sink`、`recover_document_submission`、`close`，无实例级 `submission_ids_this_call`（纳入 `tests/test_engine_ledger_coverage.py`）
- [ ] 页码映射正确（0/1 基、越界报错、内层页码、空页处理）
- [ ] 错误分类（auth/quota/rate_limit/server/timeout/sensitive/业务 code）与冷却（日额度次日零点 / 限时额度 / auth 永久 / 恢复失败不冷却）
- [ ] 账本门禁：`ledger_error` 阻止 POST、重叠页 `submission_pending` 并 `abandon`、重提另起 `ledger_key`、确定性失败收口 `lost`
- [ ] `account_gate` 包裹提交→轮询→下载、`PendingAbortTracker` 排队硬放弃（若支持 pending 态）、超体积二分切块两侧独立
- [ ] 多 Key 池（若有）：`owner_key` 绑定、按实际失败 Key 判死、全池到期复活
- [ ] `card_api_protocol` + `card_probe_plan` 均不落 `layout_parsing`
- [ ] `scripts/verify.ps1` 与 `scripts/health_report.py` 全绿

---

## 7. 反模式速查（Wrong vs Correct）

| 错误写法（曾出事故） | 正确写法 |
|---|---|
| `requests.post(...)` 散落各方法、无 `Session` / 无 `close` | 统一持有 `self._session = requests.Session()`（`trust_env=False`）并实现 `close()` |
| `self.submission_ids_this_call = []` 挂在引擎实例上 | 用 `ocr_document()` 内局部列表 + `ThreadLocalSinkMixin` |
| 先 `submit()` 拿到 ID 再写账本 | POST 前 `_reserve_chunk()`，失败即 `ledger_error` 阻断上传 |
| 重试直接覆写同一个 `ledger_key` | 第 2 次起另起 `f"{base}#r{attempts}"`，保留全部远端任务 ID |
| HTTP 403 一刀切标 `_fatal_error = "auth_error"` | 先看业务码与消息（如 `100110`→限时 `quota_error`），空 body 403→`rate_limited` |
| `orig = page["page_num"] or 0` | 显式校验 0/1 基与范围，越界或全无页码抛 `invalid_response` |
| 轮询遇 `pending` 等满 `task_timeout` (1200~1800s) | 使用 `PendingAbortTracker`，默认 300s 放弃并交兜底 |
| 没做探针就默认走 `/layout_parsing` | `card_api_protocol` 判不出返 `unknown`，明确提示补 `extra.api_protocol` |
| 把 `available` 写成方法或里面加载模型 | `@property def available -> bool`，只做轻量状态判断 |
| 恢复任务失败调 `self._mark_failure()` | 恢复是旁路补偿，失败只记日志返回 `error_type`，不影响引擎健康状态 |
