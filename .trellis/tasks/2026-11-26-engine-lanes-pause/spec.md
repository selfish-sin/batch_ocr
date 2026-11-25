# 文档级上传窗口 · 书级暂停 · 按书选模型 — 实现规格

- 状态：待批准（批准后按 tasks.md 执行）
- 日期：2026-11-26
- 上游设计：[design.md](file:///d:/projects/batch_ocr/.trellis/tasks/2026-11-26-engine-lanes-pause/design.md)
- 已确认决策：单进程 lane；书级暂停；同一本书 2 块 barrier；书全部块落库即放行下一本；出书走 OutputPool 不占窗口。

---

## 1. 目标与验收（可执行）

1. 同一账号任一时刻最多 2 个文档块在飞；同一本书 2 块一组，等齐再下一组。
2. 一本书未完成，不提交下一本的块（账号级 `book()` 独占）。
3. 暂停只在书边界生效：已提交的块跑完；暂停期间零新提交；继续后不重传。
4. 出书（run_output）异步化：书 A 出书未完成时，书 B 的识别/上传已开始。
5. 用户清单每行可选 OCR 卡片；未选=跟随批默认；GUI 生成 `--file-engines` manifest。
6. 未传 `--file-engines`、且配置 `ocr.lanes.enabled=false` 时行为与现状一致。
7. 全量 `pytest tests -q` 通过（≥842 passed, 0 failed），`scripts/verify.ps1 -Quick` = VERIFY OK。

## 2. 文件与改动（精确）

### 2.1 新增 `core/engine_lanes.py`

公开 API（测试与 main/gui 共用）：

```python
PAUSE_SIGNAL_NAME = ".pause_signal"

class WindowStopped(Exception):
    """窗口因账号不可用/止损类型而停止提交。error_type 供调用方记页错误。"""
    error_type: str

class DocumentWindow:
    def __init__(self, account: str, max_inflight: int = 2, mode: str = "barrier")
    account / max_inflight / mode            # 只读属性
    @contextmanager
    def book(self)                           # 账号级 threading.Lock，独占一本书
    def map(self, chunks, fn, *, stop_check=None, stop_types=(), label="")
        # -> (results: list[tuple[value, exc|None]], stop_type: str|None)
        # barrier: 按 max_inflight 分组并发，as_completed 等齐再下一组；
        # sliding: ThreadPoolExecutor(max_inflight) 跑全部，一个完成补一个；
        # 每组提交前 stop_check()，False 时剩余块抛 WindowStopped(error_type)；
        # 组内出现 stop_types 中的 error_type → 剩余块不再提交并记录该类型。

class WindowRegistry:
    @classmethod
    def get(cls, account, max_inflight=2, mode="barrier") -> DocumentWindow
    @classmethod
    def reset(cls)                           # 仅测试

def get_window(account, max_inflight=2, mode="barrier") -> DocumentWindow

class PauseController:
    def __init__(self, signal_path: str, poll_interval: float = 0.5,
                 status_cb=None)             # status_cb(stage=..., **kw)
    def requested(self) -> bool
    def request(self)                        # 写信号文件
    def resume(self)                         # 删信号文件
    def clear(self)                          # 同 resume
    def wait_if_paused(self, *, file=None) -> bool
        # 未请求→立即 False；请求中→status_cb(stage="暂停中")，循环 sleep 直到文件消失；
        # 真正阻塞后 status_cb(stage="暂停")，恢复后 status_cb(stage="继续")，返回 True。
    @staticmethod
    def clear_stale(path)                    # 启动时删除陈旧信号

class OutputPool:
    def __init__(self, max_workers: int = 1)
    def submit(self, fn, *a, **kw) -> Future
    def shutdown(self, wait: bool = True)

def norm_file_key(path: str) -> str          # os.path.normcase(os.path.abspath(path))

def read_engine_manifest(path: str) -> tuple[str | None, dict[str, str]]
    # 校验 version∈{1,None}、files 为 dict、键值均 str；非法抛 ValueError（中文原因）。

def resolve_card_for(path, manifest_map: dict, db_card: str | None,
                     default_card: str | None) -> str | None

def group_files_by_card(items: list[tuple[str, str | None]],
                        default_card: str | None) -> dict[str | None, list[str]]
    # 按卡片分组并保持清单原始顺序；返回 dict（普通 dict 保持插入序）。
```

约束：不得 import `main`/`gui`（避免循环依赖）；只依赖标准库。

### 2.2 `core/paddleocr_api.py`

- `PaddleOCRClient.__init__` 新增关键字参数（保持既有参数顺序不变）：
  `max_inflight_jobs: int = 2`、`window_mode: str = "barrier"`、`stop_check=None`。
- 新增 `self._submission_lock = threading.Lock()`；`submissions_this_call` 增减在锁内。
- `parse_pdf` 重写（保持返回 `(pages, errors)` 与错误前缀 `"<type>: <msg>"` 不变）：
  1. `chunks = list(_chunk_ranges(sorted(page_nums), self.chunk_pages))`。
  2. `len(chunks) <= 1 or max_inflight_jobs <= 1` → 逐块串行，每块提交前问 `stop_check`。
  3. 否则用 `DocumentWindow.map`（`window_mode`），逐块执行 `_parse_chunk`。
  4. 合并规则与 `MinerUClient.parse_pdf._merge` 同款：块异常只记该块页错误。
  5. `_STOP_ERROR_TYPES = ("auth_error", "missing_api_key", "quota_error", "timeout")`；
     组内命中后剩余块统一记 `<type>: 账号已停止提交（<触发块错误>）`。
  6. `WindowStopped` 的剩余页按 `e.error_type` 记错误。
- `_parse_chunk` 保持不变（临 PDF 由各 worker 独立生成/删除）。

### 2.3 `core/paddleocr_cloud_adapter.py`

- `PaddleCloudEngine.__init__` 新增 `account: str = "paddle-main"`、
  `max_inflight_jobs: int = 2`、`window_mode: str = "barrier"`。
- 构造时 `self.window = get_window(account, max_inflight_jobs, window_mode)`，
  并把 `self.client.max_inflight_jobs/window_mode/stop_check` 设好
  （`stop_check = lambda: self.available`）。
- `ocr_document` 内 `self.client.parse_pdf(...)` 包在 `with self.window.book():` 中。
  其余记账/止损逻辑不变。

### 2.4 `core/mineru_cloud_adapter.py`

- `MinerUCloudEngine.__init__` 新增 `account: str = "mineru-main"`（默认值，不改变调用方）。
- 文档解析调用包 `with get_window(account, max_concurrent, "sliding").book():`；
  MinerU 客户端内部并发语义不变（`sliding`）。

### 2.5 `core/database.py`

- `_migrate_tables` 的 `files` 增加 `"ocr_card": "TEXT"`。
- 新增：
  ```python
  def set_file_engine(self, file_id, card_id): ...
  def get_file_engine(self, file_id) -> str | None: ...
  ```
  UPDATE 走 `_exec`，同时刷 `updated_at`；`card_id` 为空写 NULL。

### 2.6 `main.py`

- 新增常量与函数：
  ```python
  PAUSE_SIGNAL_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".pause_signal")
  def _pause_requested() -> bool
  def _clear_pause_signal()
  ```
- `main()`：
  - 新 CLI：`--file-engines <json>`、`--pause-granularity {book}`（默认 book，其他值 `p.error` 退出码 2）。
  - 开跑前 `_clear_pause_signal()`（紧邻 `_clear_skip_signal()`）。
  - 解析 manifest：`read_engine_manifest`；卡片 id 校验基于 `model_cards.json` 的
    `visual_cards` id 集合 + `slots.ocr`；未知卡片/非法 JSON → 打印中文原因并 `sys.exit(2)`（不处理任何文件）。
  - 每个文件 `resolve_card_for(...)`，写 `db.set_file_engine(fid, card_id)`（仅非空时）。
  - 若 manifest 解析后存在至少两个不同卡，或显式传了 `--file-engines`：
    走 `run_workflow_lanes`；否则走现有 `run_workflow`。
  - `requires_single_worker` 强制 workers=1 仅在**非 lanes** 且单卡时保留；
    lanes 模式下逐页 lane 用 `args.workers`，文档 lane 恒 1。
- `run_workflow` 新增关键字参数（默认 None，保证旧调用/测试行为不变）：
  `output_pool=None`、`pause=None`、`preview=True`、`show_progress=True`。
  - `do(fp)` 开头：`if pause: pause.wait_if_paused(file=Path(fp).name)`。
  - `output` 环节：若 `output_pool` 非空，`fut = output_pool.submit(run_output, ...)`，
    `fr["_output_future"] = fut`、`fr["output"] = {"status": "queued"}`，结束该书。
  - `preview=False` 时跳过批次预览/额度打印；`show_progress=False` 时 `tqdm(disable=True)`。
- 新增 `run_workflow_lanes(db, routers, groups, output_dir, stages, *, workers, pause,
  shared_pool, **kw) -> list[dict]`：
  - 每个卡片一个 lane 线程；文档级 lane `workers=1`，逐页 lane `workers=min(workers, len(paths))`。
  - 所有 lane 共享一个 `OutputPool(1)`；lane 内异常隔离并记日志。
  - 全部 join 后 `shared_pool.shutdown(wait=True)`，再 `_drain_output_futures(results)`：
    把每个 `_output_future` 的结果写回 `result["output"]`；异常写 `result["error"]`。
- 新增 `_create_router_for(card_id, ...)`：调用 `_create_ocr_router(...)`，带进程内缓存
  `_ROUTER_CACHE: dict[str, router]`；本地引擎（rapid/xiaomi/paddleocr）共享：
  `_create_ocr_router` 新增可选 `shared_engines: dict | None`，构造前先取、构造后回填，
  键为 `"rapid" | "mineru" | "paddle-cloud" | "xf" | "xiaomi" | "paddleocr" | "extra:<id>"`。
- 文档级出书解耦（单卡路径）：`main()` 在 `ocr.document_level and set(stages) >= {"recognize","output"}`
  时创建 `OutputPool(1)` 传给 `run_workflow`，结束后 drain；否则 `output_pool=None`（行为不变）。

### 2.7 `gui.py`

- `PRECISION_DOC_LEVEL = {"mineru-ocr", "paddle-cloud"}`。
- `_preview_batch`：`document_level=("mineru" in slot.lower() or "paddle-cloud" in slot.lower())`。
- 常量 `PAUSE_SIGNAL_FILE`（与 main 同名同路径）。
- 用户清单：
  - `_add_task_row` 增加行内只读下拉（`ttk.Combobox`，values = `["跟随默认"] + [卡片显示名]`），
    存 `item["card_var"]`、`item["card_id"]`；`self.running` 时 `state="disabled"`。
  - 标题行右侧新增「本批模型」下拉 `self.batch_card_var`（默认“跟随默认（<槽位名>）”）与
    「全部跟随默认」按钮；修改批默认只影响仍为空的行使。
  - 运行中统一下拉禁用；`_finish` 恢复。
- `_build_process_cmd`：收集行级选择（path→card_id），非空则写
  `<output>/logs/.engine_map_<batch_id or "main">.json`（`{"version":1,"default":<槽位>,"files":{...}}`），
  追加 `"--file-engines", <path>`；无行级选择不追加。
- 暂停：
  - 工具栏 `停止` 左侧新增 `self.btn_pause`（运行中可用，默认禁用）；点击写 `PAUSE_SIGNAL_FILE`，
    文本变「继续」；再点删除文件恢复「暂停」。`stop()`/`_finish()` 清理信号并复位按钮。
  - `_parse_status` 处理 `stage in {"暂停中","暂停","继续"}`：写日志、更新状态栏、维护
    `self._paused`；`暂停` → 状态「已暂停（等待继续）」，`继续` → 「处理中...」。
  - 监控循环心跳：`self._paused` 时输出「⏸ 已暂停，等待继续」，不判卡死。

### 2.8 配置与兼容

- 不修改 `config.yaml` 默认文件；`ocr.lanes` 缺省用内置默认（enabled、max_inflight=2、barrier）。
- `files.ocr_card` 老库自动 ALTER；旧行 NULL 回退批默认。
- 回滚：`--file-engines` 不传 + 单卡 → 旧路径；`core/engine_lanes.py` 可整体不导入。

## 3. 测试（新增 `tests/test_engine_lanes.py`，不联网）

| 测试 | 断言 |
|---|---|
| `test_window_barrier` | 3 块、窗口 2：第 3 块开始于前 2 块都完成之后；在飞峰值 ≤2 |
| `test_window_book_atomic` | 书 A 的 `book()` 未释放时，书 B 的 `book()` 阻塞 |
| `test_paddle_quota_stops_remaining` | 第 1 块 429 → 剩余块未调用提交函数，errors 全为 quota_error |
| `test_paddle_timeout_stops_remaining` | 第 1 块 timeout → 剩余块不提交 |
| `test_manifest_resolution` | 显式文件命中 / 未列走 default / 非法 JSON 抛 ValueError |
| `test_file_engine_db_roundtrip` | 老库补列；set/get 往返；空值→None |
| `test_pause_book_boundary` | 请求后当前书完成才阻塞；resume 后返回 True 且状态回调依次含 暂停中/暂停/继续 |
| `test_pause_clears_stale` | `clear_stale` 删除已存在文件 |
| `test_output_pool_async` | pool.submit 未阻塞调用方；shutdown 后 future 可取结果 |

回归：`pytest tests -q`、`scripts/verify.ps1 -Quick`；真实冒烟（可选，2 本 paddle-cloud 观察窗口日志）。

## 4. 提交与文档

- 按逻辑单元提交（不 push）：
  1. `feat(ocr): 文档级账号上传窗口（同账号2块barrier）`
  2. `feat(ocr): 书级暂停与继续`
  3. `feat(db,cli): 按书选模型（manifest + files.ocr_card + lane调度）`
  4. `feat(gui): 用户清单行级模型选择与暂停按钮`
  5. `docs(context): 同步上传窗口/暂停/按书选模型`
- 归档时更新 `CONTEXT.md`（M 级强制）。
- `model_cards.json` 现有未提交改动属于用户，不纳入本次提交、不回滚。

## 5. 风险控制

- 不改 `core/ocr_router.py` 兜底链顺序。
- 文档客户端只在单 lane 线程内使用；`book()` 保证同账号串行。
- DB 仍走 `Database._exec` + WAL；`OutputPool(1)` 限制出书并发。
- 同一根因失败 2 次即停手换策略，不做第 3 次盲重试。

## 6. 批准

需用户批准本 spec 后才开始改代码。
