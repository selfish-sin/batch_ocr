# Design — OCR 吞吐止损与提速

## 1. 根因（证据见 `research/deepseek-truncation-probe.md`）

### 1.1 DeepSeek 的 `output_truncated` 是模型退化，不是上下文不够

- 同一本 PDF：第 10 页 `completion_tokens=426, finish_reason=stop`，正常输出 739 字；
  第 30 页 `completion_tokens=4096, finish_reason=length`，输出 16,384 字全是 `}}}`。
- 因此 `core/openai_compat_ocr.py:236-246` 把 `finish_reason=length` 一律报成
  `output_truncated`（文案「输出被 max_tokens 截断」）**误导**：真实原因是模型复读。
- 硅基流动 DeepSeek-OCR 的 `max_seq_len=8192`；`max_tokens=8192` 被
  `code 20015` 拒绝，7680 可用。现有 4096 来自 `core/extra_engines.py:146` 的默认值。
- **决策：不调大 `max_tokens`**。4096 token 对正常页（426）有 10 倍余量；调大只会让
  复读更长、单页更慢。保留 4096，并在 config 注释写明原因。

### 1.2 ModelBest lane 从未产出过一页

- `pages` 表历史累计 `ocr_engine='modelbest'` = 0 行。
- 本批它领走 215 页的书：`files.total_pages=0`、`pages=0`，但 `run_recognize`
  在 11 秒内「正常返回」，随后 `run_output` 组装 0 块报错。
- 根因尚未定位（适配器 200 但解析 0 页 / 文档级路径未写回 / 被跳过），
  本任务先止损，不修接口。

### 1.3 吞吐未被并发利用

- 每 lane `ocr_workers=1`，全批只有 4 页在飞；xf rpm=60、deepseek rpm=60 远未跑满。
- 队列按「逐页 lane 优先领 ≤300 页」分配；本批 190~265 页全部落在逐页 lane。

## 2. 变更设计

### D1 退化检测（`core/openai_compat_ocr.py`）

新增模块级 `is_degenerate_output(text) -> bool`，保守判定，宁可漏判不可误伤：

- 取输出尾部 2000 字符作为样本（复读通常在尾部也保持同一形态）；
- `unique_chars / len(sample) < 0.05`（如 `}}}` 刷屏）或
  `最常见行占比 > 0.5` 且样本行数 ≥ 10；
- 长度 < 200 字符直接判 False（短页不参与）。

调用点：`finish == "length"` 时先判退化：

```python
if finish == "length":
    etype = "degenerate_output" if is_degenerate_output(raw_text) else "output_truncated"
```

`finish == "stop"` 时也判一次，命中同样返回 `degenerate_output`（模型可能提前停止复读）。

日志文案区分：`模型复读（{chars} 字，最大 token 已用尽）` / 原有截断文案。

### D2 整本降级（`core/ocr_router.py` + `main.py`）

- `_CircuitState` 增加 `book_demoted: bool = False`（与 `quality_fails` 同级），
  随 `share_worker_state` 的 `_breaker` 共享，线程镜像一致。
- `OCREngineRouter` 新增：
  - `demote_primary_for_book()`：置位并打一次 WARNING；
  - `clear_book_demotion()`：清位（书开始/结束时调用）。
- `ocr_image` 在「是否调用主引擎」的判断处，`book_demoted` 与熔断同口径：
  跳过主引擎、直接走 fallback 链，结果里保留 `primary_error_type="book_demoted"`。
- `main.run_recognize`：
  - 书开始时 `ocr.clear_book_demotion()`；
  - 每页结果若 `primary_error_type == "degenerate_output"`，计数 +1；
  - 计数 ≥ 3 时调用 `ocr.demote_primary_for_book()`，本页仍按正常兜底；
  - 书结束时清理（异常路径也要清）。
- `degenerate_output` 在路由失败计数里按 `low_quality` 同口径处理：
  不计入 `fail_count`，只累加 `quality_fails`（避免 3 页退化就打爆基础设施熔断）。

### D3 下线死引擎（`config.yaml` + `model_cards.json` + `core/engine_lanes.py`）

用户决定：没法用的直接删掉。按清理策略，git 跟踪的源码是 C 级禁删，所以"删"落在
可达性上，四层同时断：

1. `model_cards.json`：删除 `visual_cards` 里的 `modelbest-ocr` 整条卡片（截图/名称/备注一起走），
   GUI 下拉不再出现。`_default_cards()` 本来就不含这张卡（只有 auto/paddle/rapid/mineru/xf），
   所以删掉不会被 `_ensure_builtin_cards` 补回，无需动 `removed_builtins`。
2. `config.yaml`：`engines.modelbest.enabled: false`（工厂不再构建）；
   `ocr.auto.lane_order` 改为 `["mineru-ocr", "xf-ocr"]`，注释写明下线原因与日期。
3. `core/engine_lanes.py`：
   - `AUTO_POOL_ORDER` 移除 `modelbest-ocr` 与 `deepseek-ocr`；
   - `RETIRED_CARDS` 加入 `"modelbest-ocr"`（旧配置/旧卡片也无法把它拉回池）。
4. 保留 `ADAPTER_CARDS` / `ADAPTER_ENGINES` / `core/modelbest_ocr.py`：
   删了会破坏 `extra_engines.py` 的构造分支且属 C 级；不可达即可。

DeepSeek 只退出自动分发，卡片保留：
- 历史成功 24 页、最大 935 字，密页必退化；自动分给它等于制造最慢 lane。
- 手动选卡仍可用，届时走 D2 的整本降级保护。
- `config.yaml` 的 deepseek 段保留并显式写 `max_tokens: 4096` 与注释。

### D4 识别 0 页硬门禁（`main.py: run_workflow.do`）

`run_recognize` 返回后、进入 `output` 前：

```python
done_pages = db.get_done_pages(fid)
if not done_pages:
    msg = "识别阶段 0 页产出（检查引擎是否真的写回），已跳过生成"
    db.update_file_status(fid, "error", error_msg=msg)
    db.add_log(fid, "ERROR", msg)
    fr["error"] = msg
    break
```

- 放在 `stats.get("fatal_error")` 判断之后；`output_pool` 异步分支同样先过此门禁。
- 不改变「全空白书」：空白页会写 `done + blank_skip`，`done_pages` 非空。

### D5 页级并发默认值（`main.py` + `gui.py`）

- `main.py:3891-3904`：`--ocr-workers` 未显式给且 config 未配时，
  按主引擎类型取默认：`xf/modelbest/deepseek` → 2；本地引擎（xiaomi/paddle/rapid）→ 现有值。
  判定用 `ocr.primary_engine_id`，避免再维护一张名单。
- `gui.py:356-359`「自动分发（推荐）」预设：`ocr_workers: 1 → 2`，提示文案改为
  「单本内 2 页并行（云端逐页引擎）」。本地预设不变。
- CLI `--ocr-workers` 显式值优先，保持兼容。

### D6 不做（本任务）

文档级 lane 多本并发（R8）留作后续任务：需要改 `run_auto_lanes` 的「一 lane 一本」
假设与 `account_gate` 的配额口径，单独设计与验收。

## 3. 数据流 / 契约

```
run_recognize
  └─ _ocr_worker (per page)
       └─ router.ocr_image
            ├─ book_demoted? → fallback only
            ├─ primary ok → reset counters
            └─ primary fail
                 ├─ degenerate_output → quality_fails++ (不推 fail_count)
                 └─ 其他 → 现有熔断逻辑
  └─ 每页结果携带 primary_error_type
       └─ degenerate 计数 ≥3 → router.demote_primary_for_book()
  └─ 书结束 → clear_book_demotion()
run_workflow
  └─ recognize 完成 → done 页为 0 → 标 error，跳过 output
```

- 结果字段契约不变：`primary_error_type` 已有（`main.py:1548/1557` 在用），
  只新增一个取值 `degenerate_output` 与一个内部状态 `book_demoted`。
- 数据库 schema 不变。

## 4. 风险与回滚

| 风险 | 缓解 |
|---|---|
| 退化误判把正常表格判成复读 | 阈值保守（unique<5% / 单行>50%），单测覆盖正常页样本；误判只影响该页走兜底 |
| 整本降级后兜底链也慢（本地 xiaomi） | 只对连续 3 页退化才降级；日志可见；可通过 `--ocr-card` 改回 |
| 0 页门禁误伤「全空白书」 | 空白页写 `done+blank_skip`，不会触发；单测覆盖 |
| ocr_workers=2 触发限流 | rpm=60，2 页并发远低于上限；适配器自带 RPM 闸门与 429 冷却 |
| 删卡片后旧配置/旧批次仍引用 modelbest-ocr | `RETIRED_CARDS` 在池与就绪判定两处兜底，直接排除 |
| 只剩两条 lane，MinerU 额度用尽时吞吐下降 | 日额度 5000 份，日常远未用满；耗尽会按既有逻辑降级本地链并打警告 |

回滚：卡片/配置/池、适配器+路由、并发默认值 三组独立改动，任一可单独 revert；
源码未删，恢复卡片与 enabled 即可重新启用 ModelBest。

## 5. 测试计划

- `tests/test_openai_compat_degenerate.py`（新增）：
  - 正常页文本 → False；
  - `}}}` 复读样本（取自第 30 页前 2000 字）→ True；
  - 正常 Markdown 表格 → False。
- `tests/test_ocr_router_demote.py`（新增）：
  - 连续 3 次 `degenerate_output` 后主引擎不再被调用；
  - 下一本书 `clear_book_demotion` 后恢复；
  - `degenerate_output` 不增加 `fail_count`。
- `tests/test_recognize_zero_pages.py`（新增）：
  - mock `run_recognize` 返回 0 done 页 → `run_workflow` 标 error 且不调用 `run_output`。
- `tests/test_engine_lanes.py`：补一条「自动分发池不含 modelbest / deepseek」的断言。
- 回归：`python -m pytest tests/ -q`。

## 6. 验收测量

重跑同一批 4 本（或同规模 4 本），用日志时间戳计算墙钟：

- 基线：14:29:26 → 约 39 分钟（最慢 lane）。
- 只剩 mineru + xf 两条 lane 时：mineru 约 0.8s/页，会连续吃掉 3 本（约 9 分钟）；
  xf 一本 254 页、2 页并发约 11~13 分钟 → 整批约 13~15 分钟。
- 目标：≤ 18 分钟；DeepSeek 不再自动出现；`动态取书` 只有 mineru/xf。
- 记录到任务 `implement.md` 的验证结果里，不达标则回看 D2/D5。
