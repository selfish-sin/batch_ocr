# 改动对抗式深查 - 执行计划

## 执行清单（切片顺序）

- [x] T1 建任务工件 + start（prd/design/implement）
- [x] T2 静态门禁初查：`ruff check` 改动文件、`git diff 4714f8d..HEAD` 文件清单核对（ruff 全仓历史告警 854 条，新增行无基础规则告警）
- [x] T3 S1 并发与账本逐文件审查（sink 锁/ThreadLocalSinkMixin/异常收口/extra_engines/output_identity）
- [x] T4 S2 安全边界与进程逐文件审查（server.py Host/参数/路径/看门狗/租约、gui.py、start.ps1、single_instance）
- [x] T5 S3 路由与错误语义逐文件审查（ocr_router/ocr_chains/task_errors/engine_lanes/database）
- [x] T6 S4 测试有效性逐用例核对 + 修复发现的缺陷（每缺陷一个 commit）
- [x] T7 S5 CONTEXT.md 口径核对、cleanup_scan.py 边界、全量 pytest
- [x] T8 独立复核（trellis-check）→ 无 must-fix（PASS）→ 收尾 nit `6852364` → 归档 + 回写 CONTEXT.md

## 逐文件结论

| 文件 | 结论 |
|------|------|
| `core/paddleocr_vl_cloud.py` | 通过：quota 次日零点冷却、重试每次成功 submit 独立 `ledger_key`（`#rN`）与 records；`two_phase`/旧式 sink 分支保持兼容 |
| `core/mineru_api.py` | 缺陷 R4 已修（`ThreadLocalSinkMixin._sink_local` 首访竞态） |
| `core/somark_cloud.py` / `teleocr_cloud.py` / `unisound_async_adapter.py` | 通过：仅继承 mixin；TeleOCR/SoMark/Unisound 记录对象与 sink 同 dict，`_finalized_keys` 可匹配 |
| `core/extra_engines.py` | 通过（备注：`_BUILD_FAILURES` 并发构建归属不精确，实际构建只在 main 线程，docstring 已注明） |
| `core/output_identity.py` | 通过：集合加锁 + `.get()` 防 KeyError；迁移本身仍是 add-then-migrate 旧语义（非本次回归） |
| `main.py` | 缺陷 R5/R7 已修；sink 锁区间/异常 orphan 收口/`_early_batch_guard` OSError 退出/`_acquire_batch_mutex` 通过 |
| `server.py` | 缺陷 R1 已修；Host 解析（含 `[::1]`）、参数边界、输入根+TOCTOU 复核、结果 symlink/ROOT、500 不回显、租约 fencing 通过 |
| `gui.py` | 通过：`_write_env` 注入校验 + ACL（`_save_cards` 有 try/messagebox 兜底）；taskkill 前 `poll()` 仅防 PID 复用误杀，不改变父死后的树杀语义 |
| `start.ps1` | 通过：去掉全局进程/端口清扫 |
| `core/single_instance.py` | 通过：fail-closed 显式 `OSError`，GUI/main 均捕获；命名加用户+路径哈希；`try_lock`/`is_busy` 调用方按 None/True 处理 |
| `core/ocr_router.py` | 通过：`ocr_fallback_only` 透传 image；`upstream_error_type`+`document_fallback_needed` 保留原契约 |
| `core/ocr_chains.py` | 缺陷 R3 已修（`xf`→`xf_ocr`）；`_CARD_ENGINE_IDS`/`RECOVERABLE_SUBMISSION_ENGINES`（TeleOCR 有 `recover_document_submission`）通过 |
| `core/task_errors.py` | 缺陷 R2 已修（429 词边界） |
| `core/engine_lanes.py` | 缺陷 R6 已修（合并卡片 `api_key_env` + 补测试覆盖） |
| `core/database.py` | 通过：`api_stalled_jobs` 与 `api_create_job` 同为本地朴素 ISO 时间，字符串比较一致 |
| `core/auto_dispatch.py` | 通过：仅注释，撤回的 `stop_error_types` 无残留 |
| `scripts/cleanup_scan.py` | 通过：`_rel` 用 `as_posix()`，`output/_probe_pandoc/` 前缀匹配有效；`output/logs` 由保护区先判 C |
| `CONTEXT.md` | 通过：结构层事实源、`lane_order` 事实源、max_inflight=2 与代码/config 一致 |
| 9 个测试文件（4714f8d..HEAD） | 通过（R6 补覆盖不完整分支、看门狗新用例固定时序）；新增断言均落到修复行为，无空断言；symlink 一例权限不足 skip；ruff DTZ005 在测试裸 `datetime.now()` 上属与生产同口径的已知例外 |

## 缺陷与修复

| 编号 | 位置 | 问题 | 严重度 | 处理 |
|------|------|------|--------|------|
| R1 | `server.py` 看门狗 | 仅按 `created_at` 判定，本进程仍在跑/排队的长任务会被误标 `interrupted`，完成后无法回写 `completed` | 高 | 已修 `5aae44f`：`state.active_jobs` 跟踪 + 看门狗跳过活跃集；新增测试 |
| R2 | `core/task_errors.py` | `"429"` 裸子串会把含 429 的任务号/页号误判 `rate_limited` | 中 | 已修 `94d9b60`：`\b429\b` 词边界正则 + 正反用例 |
| R3 | `core/ocr_chains.py` | `ENABLED_ENGINE_KEYS` 写 `xf`，`main._create_ocr_router` 读 `xf_ocr`，白名单键与实际配置键不一致 | 中 | 已修 `6098b2a` + 测试更新 |
| R4 | `core/mineru_api.py` | `ThreadLocalSinkMixin._sink_local` 懒初始化非原子，多线程首次并发可覆盖并丢掉已注入 sink | 中 | 已修 `d05fb16`：`__dict__.setdefault` 原子返回 + 同步竞态测试 |
| R5 | `main.py` `_engine_sink_lock` | 不可 weakref 引擎每次返回新锁=零互斥；已回收实例槽位永久残留 | 低-中 | 已修 `d05fb16`（全局回退锁）+ `b2eb5ac`（清理死槽 + 测试） |
| R6 | `core/engine_lanes.py` | `auto_card_ready` 已登记卡忽略卡片自身 `api_key_env`；新增测试声称覆盖云知声自建卡但实际走静态映射分支 | 低 | 已修 `a7b990c`：静态名+卡片 env 合并判断，补未登记卡/改名 env 用例 |
| R7 | `main.py:1922` | 仅 `upstream_error_type` 命中永久错误时日志打印 `None` | 低 | 已修 `94d9b60`，并据复核 nit 改为按实际命中类型显示 `6852364` |
| R8 | 独立复核 nit | 看门狗用例时序窗口、`create_job` 非 RuntimeError 提交异常漏清 active 标记、中文紧邻 429 保守边界注释、`auto_card_ready` 构建器把关注释 | 低 | 已修 `6852364`（复核 PASS 无 must-fix） |

## 已排除（经核对非缺陷）

- `_orphan_records` 覆盖 `_abandon_submission` 的 `lost`：`finish_submission_by_key` 有 `status NOT IN ('resolved','lost','cancelled')` 终态保护（实测复现仍为 `lost`）。
- 看门狗时间比较：`api_create_job.created_at` 与看门狗 cutoff 均为 `datetime.now().isoformat()` 本地朴素格式，比较口径一致。
- `gui.py` taskkill `poll()` 复核：父进程已退出时 `taskkill /T` 本就无从杀树，改写只避免 PID 复用误杀，无新回归。
- `PaddleVLEngine` 重试多账本行：base 行与 `#rN` 行独立收口，重试耗尽每行可恢复（已有测试断言 6 行/6 个 job_id）。
- `cleanup_scan._rel` 使用 `as_posix()`，新日志分类分支可命中。

## 保留取舍 / 未修项

- API 不加 token、Host 白名单含 `testserver`、默认输入根=项目根+临时目录、`icacls` 失败仅 warning：既有设计口径。
- `extra_engines._BUILD_FAILURES` 并发构建归属不精确（当前构建只在主线程调用）。
- 异常 orphan 收口保持 `unknown` 防双倍计费（有测试锁行为）。
- 看门狗跳过本进程 `active_jobs` 后，只覆盖「worker 已返回但收口落库失败」与「DB 无对应活跃任务的悬挂行」；若 worker 线程本身永不返回（进程内卡死），该 job 不再被 DB 级看门狗标 interrupted（代偿：避免误杀长跑长任务；进程崩溃/重启仍由新 generation 的 `api_interrupt_stale_jobs` 收口）。
- GUI `_save_cards_quiet` 遇含换行的 Key 抛 `ValueError`（校验本意；`_save_cards` 有弹窗兜底）。
- symlink 越界用例在无权限环境 skip（全量 1 skipped）；真实 GUI/API 环境人工验收未做。
