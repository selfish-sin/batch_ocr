# 实现任务清单

规格：[spec.md](file:///d:/projects/batch_ocr/.trellis/tasks/2026-11-26-engine-lanes-pause/spec.md)

## P0 — 上传窗口（止血）

- [x] T1 新建 `core/engine_lanes.py`：`WindowStopped`、`DocumentWindow`（`book()` + `map()` barrier/sliding）、
      `WindowRegistry`/`get_window`、`norm_file_key`、`read_engine_manifest`、`resolve_card_for`、`group_files_by_card`。
- [x] T2 `core/paddleocr_api.py`：`PaddleOCRClient` 增加 `max_inflight_jobs`/`window_mode`/`stop_check`；
      `parse_pdf` 改为分组并发 + 停止类型止损；`submissions_this_call` 加锁。
- [x] T3 `core/paddleocr_cloud_adapter.py`：`window.book()` 包 `parse_pdf`；新参数透传；`stop_check=available`。
- [x] T4 `core/mineru_cloud_adapter.py`：`window.book()`（sliding）包文档解析。
- [x] T5 `gui.py`：`PRECISION_DOC_LEVEL` 加 `paddle-cloud`；`_preview_batch` 的 `document_level` 判定同步。
- [x] T6 新增 `tests/test_engine_lanes.py`：窗口 barrier、book 原子、quota/timeout 止损。
- 验证：`pytest tests/test_engine_lanes.py tests/test_cloud_engines.py -q` → 通过。
- 提交：`feat(ocr): 文档级账号上传窗口（同账号2块barrier）`。

## P1 — 书级暂停

- [x] T7 `core/engine_lanes.py` 增加 `PauseController`（request/resume/wait_if_paused/clear_stale）。
- [x] T8 `main.py`：`PAUSE_SIGNAL_FILE`、`_pause_requested`、`_clear_pause_signal`；开跑前清理陈旧信号；
      `run_workflow.do()` 书边界调用 `pause.wait_if_paused(file=...)`；`--pause-granularity book`。
- [x] T9 `gui.py`：暂停/继续按钮、`PAUSE_SIGNAL_FILE` 写入/删除、`[STATUS]` 三态渲染、心跳不判卡死。
- [x] T10 测试：`test_pause_book_boundary`、`test_pause_clears_stale`。
- 验证：`pytest tests/test_engine_lanes.py -q` → 通过；`verify.ps1 -Quick` → VERIFY OK。

## P2 — 按书选模型（后端）

- [x] T11 `core/database.py`：`files.ocr_card` 迁移 + `set_file_engine`/`get_file_engine`；测试往返。
- [x] T12 `main.py`：`--file-engines` 解析与预检（未知卡/非法 JSON → exit 2）；按文件解析卡片并写 DB。
- [x] T13 `main.py`：`_create_ocr_router(shared_engines=...)` + `_ROUTER_CACHE`；`run_workflow_lanes`；
      `run_workflow` 增加 `output_pool`/`pause`/`preview`/`show_progress`；`OutputPool` 出书解耦与 drain。
- [x] T14 测试：manifest 解析、DB 迁移、OutputPool 异步、lane 分组。
- 验证：`pytest tests/test_engine_lanes.py tests/test_cloud_engines.py -q` → 通过。

## P3 — GUI 行级选模型 + 回归

- [x] T15 `gui.py`：行内模型下拉、本批模型下拉、全部跟随默认、运行中禁用。
- [x] T16 `gui.py`：`_build_process_cmd` 生成 manifest 并追加 `--file-engines`（含输出目录确保存在）。
- [x] T17 全量 `pytest tests -q`（874 passed）+ `scripts/verify.ps1 -Quick`（VERIFY OK）。
- [x] T18 lane 装配离线冒烟：`test_document_lane_single_book_page_lane_parallel` 锁文档 lane=1、逐页 lane=workers、共享输出池（真实云端 2 本冒烟需 Key，未跑）。
- [x] T19 更新 `CONTEXT.md`（文件索引、CLI、并发/暂停/按书选模型、坑点）。

## 完成判定

- [x] 验收 1~7 全过（spec §1）
- [x] 无新增 `database is locked`（DB 仍走 `_exec` + WAL）
- [x] 陈旧 `.pause_signal` 启动清理；停止/完成清理
- [x] 未 push；`model_cards.json` 用户改动未动
