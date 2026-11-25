# 多批次并行（云引擎隔离）· 交接书

> 写给 3 个并行工作的 Agent。**先读完本文再动代码**，边界与硬约束都在这里，不要自行发挥。
> 生成时间：2026-11-25 深夜。项目根：`d:/projects/batch_ocr`。

---

## 0. 一页摘要

**目标**：用户有 400+ 本书要 OCR。要**同时跑多批**（每批一份文件清单），**每批绑一个云引擎，云引擎之间彻底隔离**（各自额度/限流/熔断/日志），**本地引擎由多批共用**（会排队，不承诺加速）。

**不在目标内**：一本书内多引擎混跑、页级引擎切换、动态负载均衡引擎池。这些明确不做。

**做法**：GUI 已经是 `subprocess.Popen(main.py)` 单任务。改成能同时管 N 个子进程，每个子进程带不同的 `--primary` 和 `--batch-id`。进程级隔离天然满足"云引擎彻底隔离"，改动量最小。

**关键洞察**：`--workers`（文件级并发）早就实现了，只是 `config.yaml` 里 `batch.max_workers` 默认 1，从来没打开过。第一批提速不一定需要新模型。

---

## 1. 当前状态（务必以此为准）

### 1.1 运行与数据

| 项 | 值 |
|---|---|
| 数据库 | `output/batch_ocr.db`，SQLite **WAL + `busy_timeout=5000`**，`isolation_level=None`，进程内 `threading.Lock()` 串行写入 |
| `files` 表字段 | `id, path, filename, status, total_pages, processed_pages, error_msg, stage_status, created_at, updated_at` —— **没有 batch_id / run_id** |
| 已有表 | `files, pages, glm_usage, usage_runs, usage_calls, logs` |
| 主引擎 | `model_cards.json` → `slots.ocr = "xf-ocr"`（讯飞 MaaS，限免至 2026-12-31） |
| 卡池 | `visual_cards` 6 张（xiaomi-ocr / paddleocr / rapid-ocr / mineru-ocr / paddle-cloud / xf-ocr）、`text_cards` 0 张、`struct_cards.layers` 若干 |
| 日志 | `output/logs/batch_ocr.log`（**所有批次共用一个文件**） |

### 1.2 并发能力盘点

| 能力 | 代码位置 | 现状 |
|---|---|---|
| 文件级并发 | `run_workflow` → `ThreadPoolExecutor(max_workers=workers)`（main.py，约 1783 行） | 已实现；默认 `batch.max_workers: 1` |
| 页级并发 | `run_recognize` → `ThreadPoolExecutor(max_workers=ocr_workers)`（main.py，约 1021 行） | 已实现；自动档：Rapid→2，其他→1 |
| 预渲染缓冲 | `max_inflight`（默认 `ocr_workers×2`） | 已实现 |
| 线程级 router 镜像 | `_thread_local_ocr_router(base)`（main.py，约 190 行） | 每线程新建 router，**熔断状态不共享**，只共享 usage 记账 |
| 文档级引擎强制串行 | `if getattr(ocr, "requires_single_worker", False): workers = 1`（main.py，约 2701 行） | 主引擎选 MinerU/Paddle 云时并发被强制归 1 |
| GUI 任务管理 | `gui.py`：`self.running` / `self.process`（约 703 行）、`subprocess.Popen`（约 2739 行） | **单任务**，开第二批会覆盖第一批 |

### 1.3 引擎接口契约（新增引擎必须实现）

**逐页引擎**：
```python
engine.engine_id: str                      # 稳定 id，落库与统计都用它
engine.available: bool                     # 属性
engine.per_page_supported = True
engine.document_level = False
engine.requires_single_worker = False
engine.ocr_image(image: PIL.Image) -> dict
    # 成功: {"text", "confidence", "words", "engine", "elapsed_sec"}
    # 失败: 额外 {"error", "error_type", "error_code"}
engine.take_usage() -> list[dict]          # 用量记账（可为空列表）
```

**文档级引擎**：
```python
engine.document_level = True
engine.requires_single_worker = True
engine.ocr_document(filepath, page_nums, assets_dir=None) -> dict
    # {"ok": bool, "pages": {page_num: markdown}, "errors": {page_num: msg},
    #  "engine": engine_id}
```

**`error_type` 语义（决定是否计熔断、是否重试）**：
- 页面属性（**不计熔断、不重试**）：`sensitive_content`、`low_quality`、`empty_result`、`output_truncated`
- 瞬时（计冷却/熔断，保留重试预算）：`network_error`、`server_error`、`rate_limited`、`timeout`、`endpoint_error`
- 永久：`missing_api_key`、`auth_error`、`quota_error`

---

## 2. 今天已经做完的（不要重做）

提交 `fc2e45f refactor(ocr): 兜底链 v3 —— 本地优先、云端多档、pending 硬止损`

1. **兜底链顺序反转**：主引擎失败 → 本地 `xiaomi→paddle→rapid` → 云端 `paddle-cloud→mineru` → error。
   - `core/ocr_router.py` 删除了「配了 `document_fallback` 就主引擎一失败即 defer」的早退；
   - 熔断打开时只跳过主引擎，本地链照常接管；
   - 本地链全败才返回 `document_fallback_needed` + `local_chain_failed=True`。
2. **文档级兜底改多档**：`document_fallback` 从单槽位改为**有序列表** `document_fallbacks`（`paddle-cloud → mineru`）；`_rescue_with_document_fallback` 逐档 try，救回的页立即剔除；落库引擎名取 `res["engine"]`，不再写死 `"mineru"`。
3. **pending 硬止损**：`mineru.pending_abort_seconds=300`、`paddle_cloud.pending_abort_seconds=600`，连续拿不到 running/首页进度就抛 `timeout` 交下一档。
4. **讯飞审核码**：400 的 `10040/10014`（响应体含"根据相关法律法规/不予显示"）归 `sensitive_content`，不计熔断、不重试（`core/xf_ocr_adapter.py`）。
5. **日志加文档标识**：逐页进度行与云端救援行带 `[书名]`。

**验证基线**：全量 `pytest tests -q` → **813 passed**；`scripts/verify.ps1 -Quick` → OK。
**改动清单**：`CONTEXT.md`（兜底链 v3 段 + 坑点 71 + 当前状态块）、`config.yaml`（paddle_cloud 段、pending_abort_seconds）、`scripts/health_report.py`（去掉过时的"无作用配置"判定）。

**未验证**：真实批次端到端（需重启 GUI 跑一本有失败页的书）。

---

## 3. 三个 Agent 的任务边界

> **文件所有权是硬边界**。只改自己名下的文件；需要别人文件里的改动，写进交接备注，不要自己动手。

### Agent A — 后端：批次维度 + 引擎绑定

**独占文件**：`main.py`、`core/database.py`
**可新增**：`tests/test_batch_parallel.py`

任务：
1. `main.py` argparse 新增：
   - `--primary <card_id>`：覆盖 `config.yaml slots.ocr`，只影响本进程
   - `--batch-id <name>`：批次标识，默认按输入目录名生成
   - `--list-batches`：打印各批次进度后退出
2. `core/database.py`：
   - `files` 表新增 `batch_id TEXT`，走 `_migrate_tables`；建 `idx_files_batch` 索引
   - 新增 `set_file_batch(fid, batch_id)`、`list_batches()`、`get_batch_summary(batch_id)`
3. `_create_ocr_router` 支持按 card_id 构建（`--primary` 传入时优先）
4. **接入 Agent B 的工厂**：`from core.extra_engines import build_extra_engines`，把返回的引擎并入 `engine_map`（B 交付后接，之前用 `try/except ImportError` 兜住）
5. 进程级日志隔离：`--batch-id` 存在时，日志文件名改为 `batch_ocr_<batch_id>.log`（`_setup_logging` 里按参数决定）

**验收**：
- `python main.py -i <某目录> --primary rapid --batch-id smokeA --workers 1 --stages recognize` 能跑通
- `sqlite3` 查 `files` 有 `batch_id='smokeA'`
- 同时起两个进程（`--batch-id A` / `--batch-id B`），两个日志文件互不混写

### Agent B — 新云引擎适配器（**不要碰 main.py**）

**独占文件**：新建 `core/openai_compat_ocr.py`、`core/modelbest_ocr.py`、`core/extra_engines.py`
**可改**：`config.yaml`（只加 `ocr.engines` 下的新段）
**可新增**：`tests/test_extra_engines.py`

任务：
1. `core/openai_compat_ocr.py`：通用 OpenAI 兼容逐页 OCR（`/chat/completions` + `image_url`）
   - 参数化：`base_url`、`model`、`prompt`、`api_key_env`、`max_tokens`、`max_image_side`、`rpm`、`strip_marks`
   - **进程内按 `engine_id` 共享 RPM 令牌桶**（多线程领同一份配额，避免一起撞 429）
   - `strip_marks` 复用 `core/xf_ocr_adapter.py` 的 `strip_vl_marks` 思路（`<|LOC_n|>` 等标记）
   - 错误语义按 §1.3
2. `core/modelbest_ocr.py`：
   - **逐页**：`POST /v1/document-parse`，body `{model, image: dataURI, upright, recognize_seal:false}`，取 `choices[0].message.content` 作为 Markdown（**实测 2.1s/页，输出标准 Markdown + 版面**）
   - **文档级（可选，二期）**：`/v1/document-parse/jobs`（最多 500 页、有 `DELETE` 取消端点）
   - Key 走 `MODELBEST_API_KEY`
3. `core/extra_engines.py`：`build_extra_engines(cfg) -> dict[engine_id, engine]`
   - 由 Agent A 在 `_create_ocr_router` 里调用
   - 内部按 `config.yaml` 开关与 `os.getenv(api_key_env)` 判断是否构建，缺 Key 返回空 dict 或跳过
4. `config.yaml` 新增段（示例）：
```yaml
    siliconflow:
      enabled: true
      api_key_env: SILICONFLOW_API_KEY
      base_url: https://api.siliconflow.cn/v1/chat/completions
      model: PaddlePaddle/PaddleOCR-VL-1.5
      prompt: "OCR:"          # 官方推荐极简提示词，长中文指令会让模型复读
      max_tokens: 4096
      rpm: 60
    modelbest:
      enabled: true
      api_key_env: MODELBEST_API_KEY
      base_url: https://api.modelbest.cn/v1/document-parse
      model: MiniCPM-OCR-1.0
      rpm: 60
```

**验收**：
- 单页实调，硅基流动输出不含 `<|LOC_` 残留、ModelBest 输出为 Markdown
- 缺 Key 时 `build_extra_engines` 返回 `{}` 且不抛异常
- `pytest tests/test_extra_engines.py` 全绿

### Agent C — GUI 多任务

**独占文件**：`gui.py`
**依赖**：Agent A 的 `--primary` / `--batch-id`

任务：
1. `self.process` / `self.running` → `self.tasks: dict[str, dict]`，每个 task 持有 `{process, batch_id, primary, log_tab, started_at, ...}`
2. 任务面板：一行一批，显示「清单名 / 引擎 / 已处理/总页 / 状态 / 停止按钮」
3. 日志：每任务一个 tab（或一个带批次前缀的统一面板）
4. 启动限制：`max_concurrent_batches`（建议 4），超限排队
5. 停止：只 kill 选中的 task，不再全杀
6. 退出清理：遍历所有 task 的 pid 做 `taskkill /F /T`

**验收**：
- 同时启 2 批，两份日志互不串
- 单独停掉 1 批，另 1 批继续
- 退出 GUI 时无残留子进程

---

## 4. 共享契约（三边都必须遵守）

| 约定 | 内容 |
|---|---|
| 引擎 id | 落库与统计只用 `engine.engine_id`，不用类名 |
| 批次 | `batch_id` 由 A 负责落库；B/C 只读写字符串，不自造格式 |
| 日志 | 每批一个 `output/logs/batch_ocr_<batch_id>.log`；**不要**往共享文件追加 |
| Key | **只从环境变量读**，`.env` 是唯一存储位置；任何 json/yaml 里禁止出现明文 Key |
| 数据库写 | 一律走 `Database._exec`，不要自己开连接 |
| 错误分类 | 严格按 §1.3 的 `error_type`，不要新造类型名 |

---

## 5. 硬约束（违反即回滚）

1. **不要改 `.trellis/spec/` 与 `CONTEXT.md` 的结构**，只允许在 `CONTEXT.md` 的坑点表/当前状态块追加。
2. **不要删 `vendor/`、`output/` 正式产物、`_jobs/`、`tools/`**。
3. **不要在代码里写 Key**，也不要 `git add` 任何带 Key 的文件。
4. **不要改 `model_cards.json` 里的明文 Key**（历史遗留，见 §7 风险），但**新增卡片一律用 `api_key_env`**。
5. **不要碰 `core/ocr_router.py` 的兜底链顺序**（今天刚定，有 813 条测试锁）。
6. **提交纪律**：一个逻辑单元一个 commit，格式 `<type>(<scope>): <desc>`；`push` 必须用户批准。
7. **同根因失败 2 次换策略**，禁止第 3 次盲重试。

---

## 6. 验证清单

| 层 | 命令 | 期望 |
|---|---|---|
| 全量测试 | `D:\path\python.exe -m pytest tests -q` | 813+ passed，0 failed |
| 项目验收 | `powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify.ps1 -Quick` | `VERIFY OK` |
| 语法 | `python -m py_compile <改动文件>` | 无输出 |
| 并发冒烟 | 同时起 2 个 `--batch-id` 进程 | 2 个日志文件、db 里 2 个 batch_id |
| 引擎冒烟 | 单页调新适配器 | 文本非空、无 `<|LOC_` 残留 |

---

## 7. 已知坑与风险

| # | 坑 | 说明 |
|---|---|---|
| 1 | **`files` 表没有批次维度** | 多进程同时写，`status=done` 的统计会把不同批混在一起。A 必须先加 `batch_id` |
| 2 | **GUI 单任务** | `self.process` 单引用，开第二批会覆盖第一批的句柄 → 第一批变孤儿进程。C 必须先改结构 |
| 3 | **`requires_single_worker` 一票否决** | 主引擎是文档级（MinerU/Paddle 云）时 `workers` 被强制归 1。多批次靠多进程绕开，不靠这个参数 |
| 4 | **本地引擎不会因并行变快** | xiaomi 是单个 llama-server HTTP 服务，多进程共用在服务端排队；Paddle 本地每进程可能各起 worker，显存/内存翻倍 |
| 5 | **文档级引擎实例非线程安全** | `MinerUClient.submissions_this_call` 是实例变量，同进程多线程调用会互相污染计数。多批次用多进程天然规避 |
| 6 | **SQLite 多进程写** | 4 进程 × 2 页并发 ≈ 3 写/秒，WAL 可承受；若日志出现 `database is locked`，说明并发开过头，降 workers |
| 7 | **`model_cards.json` 有明文 Key** | `struct_cards.layers` 里 AMD/opencode/openrouter 三条带明文 `api_key`。**不属本次范围**，但新增任何卡片禁止再写明文 |
| 8 | **`config.yaml` 有历史注释失真** | 部分注释仍写"slots.ocr=mineru-ocr"，实际已是 `xf-ocr`。改动时顺手修正注释，不要信注释 |
| 9 | **讯飞 400 审核页** | 归 `sensitive_content` 后不计熔断、不重试；测试里不要断言它会重试 |
| 10 | **同输出目录互斥锁（多批次的关键约束）** | `gui.py` 约 2728 行：`if is_busy(batch_mutex_name(self.output_var.get()))` → **同一个 `-o` 输出目录只允许一个批次**。历史事故：3 批并发共用输出目录 → 互相标"中断" + 重复上传。所以**每批必须给不同的 `-o`**，Agent A 应在 `--batch-id` 缺省时按输出目录生成，并在启动前检查互斥 |
| 11 | **测试 `inspect.getsource` 会被 linecache 污染** | `tests/test_mineru_quota.py::test_no_arg_binds_one_param` 原先用 `inspect.getsource`，全量跑时偶发误报。已改成直接读 `core/database.py` 源码段（2026-11-25 修）。后续不要再写源码文本断言用 inspect |

---

## 8. 新引擎调研结论（2026-11-25 实测/查证）

### 8.1 已实测

| 引擎 | 端点 | 速度 | 输出 | 结论 |
|---|---|---|---|---|
| 硅基流动 `PaddlePaddle/PaddleOCR-VL-1.5` | `POST https://api.siliconflow.cn/v1/chat/completions` | 首测 169s（**因用了长中文 prompt 导致复读**） | 官方提示词是极简 `OCR:`；会吐 `<|LOC_n|>` 标记 | 可用，但**提示词必须用 `OCR:`**，否则会跑到截断 |
| ModelBest `MiniCPM-OCR-1.0` | `POST https://api.modelbest.cn/v1/document-parse` | **2.1 s/页（360KB PNG，150dpi）** | 标准 Markdown（`## 标题` + 正文），附 9 个版面 block | **推荐**：比讯飞快，且直接给 Markdown + 版面 |
| ModelBest 异步 | `POST /v1/document-parse/jobs` | 未实测 | PDF 最多 500 页，服务端 144 DPI | 可作文档级引擎，**有 `DELETE` 取消端点**（MinerU 没有） |
| ModelBest `MiniCPM-OCR-Jev` | `POST /v1/chat/completions`，`model=MiniCPM-OCR-Jev` | 未实测 | 返回 `prob_yes` 质量分（0~1，阈值 0.5） | **可强化质量门**：用它给现有 OCR 结果打分，替代纯文本启发式 |

### 8.2 仅查证、未实测

| 引擎 | 说明 |
|---|---|
| ModelVerse `hy4-flash` | **文本模型，不能 OCR**。只可用于结构层（章节切分）。已注册到 `struct_cards.layers`，走 `MODELVERSE_API_KEY` |
| ModelBest `MiniCPM-V-4.7-1B / 35B-A3B` | 通用多模态，非专用 OCR；可作备用 |
| 硅基流动 `deepseek-ai/DeepSeek-OCR` | 同 Key 可见，未评估 |

### 8.3 Key 存放（已落地，勿重复添加）

`.env` 已有：
```
SILICONFLOW_API_KEY / SILICONFLOW_BASE_URL / SILICONFLOW_OCR_MODEL
MODELVERSE_API_KEY / MODELVERSE_BASE_URL / MODELVERSE_OCR_MODEL
```
待加：`MODELBEST_API_KEY`（用户给的 `sk-live-...` 尚未写入，由 Agent B 的第一步补）

---

## 9. 建议的实施顺序

1. **A 先做 `--primary` + `--batch-id` + `files.batch_id`**（半天），这是后面两者的地基
2. **B 同时做适配器**（不依赖 A），交付 `build_extra_engines`
3. **A 接入 B 的工厂**，注册新卡片
4. **C 最后做 GUI 多任务**（依赖 A 的 CLI）
5. 全链路冒烟：4 批同时跑，观察吞吐与 `database is locked`

---

## 10. 交接备注（Agent 之间留言区）

- A → B：`build_extra_engines(cfg)` 的签名固定为 `build_extra_engines(cfg: dict) -> dict[str, Any]`，key 是 `engine_id`。
- B → A：新引擎的 `engine_id` 用 `siliconflow` 和 `modelbest`，落库统计按这两个名字聚合。
- C → A：需要 `--list-batches --json` 输出便于 GUI 画进度条，A 负责加。
