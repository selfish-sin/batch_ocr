# Implement — OCR 吞吐止损与提速

> 顺序按「先止损、后提速」。每个阶段一个 commit，失败以 `[WIP-FAIL]` 提交，不攒批。

## 阶段 0：准备（不改生产行为）

- [x] 0.1 把第 30 页的 `}}}` 复读样本截取为测试夹具
      （`tests/fixtures/degenerate_deepseek_page30.txt`，取前 4000 字），
      不联网、不依赖真实 PDF。
      - 实际样本：探针只保留了第 30 页前 220 字真实前缀；夹具用该前缀循环到 4000 字。
- [x] 0.2 记录基线：本批 4 本的时间戳与 lane 分配（已写入 `prd.md` Background）。

验证：`ls tests/fixtures/` 存在样本；无代码改动。

## 阶段 1：P0 止损

- [x] 1.1 `core/openai_compat_ocr.py`：新增 `is_degenerate_output()`，
      `finish_reason` 分支改为先判退化再报截断；日志文案区分。
- [x] 1.2 新增 `tests/test_openai_compat_degenerate.py`：
      正常页 False、`}}}` 样本 True、Markdown 表格 False。
      验证：`python -m pytest tests/test_openai_compat_degenerate.py -q`
- [x] 1.3 `core/ocr_router.py`：`_CircuitState.book_demoted`、
      `demote_primary_for_book()` / `clear_book_demotion()`；
      `ocr_image` 跳过主引擎分支；`degenerate_output` 按 `low_quality` 口径计数。
- [x] 1.4 新增 `tests/test_ocr_router_demote.py`：
      连续 3 次退化后不再调用主引擎；清位后恢复；`fail_count` 不增长。
- [x] 1.5 `main.py run_recognize`：书开始清位、逐页计数、阈值 3 触发降级、
      书结束清位（含异常路径）。
      - 计数在 router 层完成（`degenerate_in_book`，随共享 breaker）；`run_recognize`
        书开始/正常结束/异常结束清位。
- [x] 1.6 `main.py run_workflow.do`：recognize 后 0 done 页 → 标 error + 跳过 output；
      新增 `tests/test_recognize_zero_pages.py`（mock recognize，断言不调用 run_output）。
- [x] 1.7 下线死引擎（四层同时断）：
      - `model_cards.json`：删除 `visual_cards` 里 `modelbest-ocr` 整条卡片；
      - `config.yaml`：`engines.modelbest.enabled: false`；
      - `config.yaml`：`lane_order` 改为 `["mineru-ocr", "xf-ocr"]`（modelbest / deepseek 都移除）
        并加日期与原因注释；`engines.deepseek` 显式写 `max_tokens: 4096` + 复读注释；
      - `core/engine_lanes.py`：`AUTO_POOL_ORDER` 移除 modelbest/deepseek；
        `RETIRED_CARDS` 加入 `"modelbest-ocr"`（DeepSeek 也一并退役出池；2026-12-01 用户后续删除卡片，不再保留手动卡）。
- [x] 1.8 `tests/test_engine_lanes.py`：断言自动分发池不含 modelbest / deepseek；
      旧 `lane_order` 含 modelbest 时也被 `RETIRED_CARDS` 过滤。

验证：
```bash
python -m pytest tests/test_openai_compat_degenerate.py tests/test_ocr_router_demote.py tests/test_recognize_zero_pages.py tests/test_engine_lanes.py -q
```

审查点：`oct_image` 分支是否所有返回路径都带 `primary_error_type`；
线程镜像（`share_worker_state`）是否共享同一个 `_breaker`；异常路径是否清位。
- 已覆盖：fallback 成功/失败/最终返回均透传 `primary_error_type`；镜像测试通过；
  `run_recognize` 起始、正常结束、异常结束清位。

提交：`fix(ocr): 下线 ModelBest/DeepSeek 自动分发，DeepSeek 复读止损与 0 页门禁`

## 阶段 2：P1 页级并发

- [x] 2.1 `main.py:3891-3904`：未显式指定 `--ocr-workers` 时，云端逐页主引擎默认 2，
      本地引擎保持 1；保留 CLI/config 覆盖。
- [x] 2.2 `gui.py:356-359`「自动分发（推荐）」预设 `ocr_workers: 1 → 2`，提示文案同步。
- [x] 2.3 补一条默认值单测（`tests/test_ocr_workers_default.py`），并跑 `main.py --help`。

验证：
```bash
python main.py --help
python -m pytest tests/ -q
```

审查点：显式 `--ocr-workers 1` 必须仍生效；本地引擎不得被抬到 2。
- 已覆盖：显式 CLI 分支不变；本地/文档级/编排引擎由 `default_ocr_workers_for_primary` 保持 1。

提交：`perf(ocr): 云端逐页引擎默认 2 页并发`

## 阶段 3：真实批次验收（需要用户确认额度）

- [ ] 3.1 请用户确认后，用同一批 4 本重跑，记录起止时间与每 lane 进度。
- [ ] 3.2 断言：
      - 总时长 ≤ 18 分钟；
      - 单本 DeepSeek 退化尝试 ≤ 3 页（仅手动选卡时）；
      - `动态取书` 只有 mineru-ocr / xf-ocr；
      - GUI 卡片列表无 ModelBest；
      - 不再出现 `assemble_blocks: page_blocks 为空`。
- [ ] 3.3 若未达标：先看 D2/D5 是否生效（日志应有「已整本降级」「页级并发 2」）。

> 未执行：真实批次会消耗云端额度，需用户明确确认后另跑。

## 阶段 4：收尾

- [x] 4.1 `trellis-update-spec`：把「DeepSeek 截断=复读」「0 页门禁」写进
      `.trellis/spec/backend/runtime-regression-contracts.md`。
- [x] 4.2 回写 `CONTEXT.md` 坑点（新增编号）与本任务结论。
- [x] 4.3 提交（按工作流 3.4 的批量确认流程），不 push。

## 验证结果（2026-12-01）

- 定向：`126 passed, 5 subtests passed`（退化、降级、0 页门禁、分发池、既有路由）。
- 全量：`1094 passed, 61 subtests passed`（阶段 1 后、阶段 2 修改前后各跑一次）。
- `python main.py --help`：OK。
- 未做：真实 4 本批次（阶段 3，需额度确认）。
