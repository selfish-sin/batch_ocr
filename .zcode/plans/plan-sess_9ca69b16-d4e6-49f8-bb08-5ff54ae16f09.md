## 目标
整理 OCR 产线的 fallback 链与 fallback 逻辑：**配置化（默认值不变、行为零变化）→ 删死代码 → 文档级兜底逻辑收拢 → 文档校正 → 测试回归**。

## 1. 配置化（行为零变化）

**1a. fallback 顺序配置化**（现硬编码 `main.py:1387`）
- `config.yaml` 的 `ocr.engines` 下加 `fallback_order: ["vlm-ocr", "glm-ocr", "paddleocr", "rapid-ocr"]` + 注释
- `main.py` 顶部加模块常量 `_DEFAULT_FALLBACK_ORDER`；`_create_ocr_router` 改为读 `ocr_eng_cfg.get("fallback_order")`，缺失/非法类型回退默认；未知 id 已由现有循环跳过逻辑兜住
- `_load_config` 默认 dict（main.py:1034-1043）镜像加该 key

**1b. 熔断参数配置化**（现硬编码 `ocr_router.py:61-62`，测试未锁死 5/30 数值）
- `OCREngineRouter.__init__` 加关键字参数 `cb_failure_threshold: int = 5, cb_cooldown_sec: float = 30.0`，赋值给现有 `_cb_threshold`/`_cb_cooldown_sec`；状态机语义不动
- `config.yaml` 的 `ocr:` 下加 `circuit_breaker: {failure_threshold: 5, cooldown_seconds: 30}` + 注释
- `_create_ocr_router` 读取并透传；**`_thread_local_ocr_router`（main.py:118-145）克隆 router 时必须透传这两个参数**，否则线程镜像会重置回默认值

## 2. 删死代码（已确认删除）
- 删除 `core/paddleocr_vl_adapter.py`、`core/paddleocr_vl_worker.py`（零引用，git 历史可回溯）
- `main.py:1243-1244` 的 `paddleocr_vl` 旧配置 key 兼容垫片删除
- `ocr_router.py:129` DPI 元组去掉 `"paddleocr-vl"`；`_infer_engine_id`（:76）过时注释「旧 VL 类名」删除
- **保留**：`gui.py:2130` 显示映射与 `main.py:1102`/`gui.py:2752` 退役卡片迁移集合（历史 db 行/旧 slot 兼容，删了会显示裸字符串）
- 小一致性修正：`engine_map["vlm-ocr"]` 的 engine id 从 `"vlm-ocr"` 改为 `"vlm"`，使 usage/page 引擎字符串符合 CONTEXT.md:139 规范集（配置 key 空间仍是卡 id "vlm-ocr"，不受影响；无测试锁死 "vlm-ocr" 字符串）

## 3. 文档级兜底逻辑收拢（`run_recognize`，行为不变）
- `main.py:451-474` 的 2.5（document_level 主分支）与 2.6（前置兜底钩子）分支体完全相同 → 抽 `_apply_document_pages(db, engine, ...) -> (pnums, used_engine)` 共享
- `main.py:677-691` 的 2.7 后置救援 → 抽 `_rescue_with_document_fallback(...) -> (error_pages, used_engine)`
- 语义严格保持：test_document_ocr.py 是黑盒（经 run_recognize 断言 DB/引擎调用），抽取安全

## 4. 文档校正（三处与现状不符）
- **CONTEXT.md**：档位表退役行措辞、fallback 描述（:26）补「顺序可配 `ocr.engines.fallback_order`」、配置节加 `fallback_order`/`circuit_breaker`、关键文件表 `ocr_router.py` 行补「熔断参数可配」；同步文件索引与当前状态（AGENTS.md 强制）
- **README.md**：`:19` 「兜底链 GLM → MinerU → Rapid」→ 改为「VLM → GLM → PaddleOCR → RapidOCR（文档级 MinerU 不参与逐页兜底，可配 mineru.fallback 整本接管）」；§6.2 配置块补 vlm / mineru.fallback / fallback_order / circuit_breaker，修正「mineru 可选高质量本地」→ 云端文档级
- **.trellis/spec/backend/error-handling.md**：重写「Fallback Chain」节（:52-54，现只写 GLM→Rapid 且无 VLM/Paddle/熔断/文档级）为实际链路；删除「Scenario: PaddleOCR-VL Local Fallback」（:208-263，随文件删除而过时）

## 5. 测试与回归
- 新增测试：
  - `tests/test_ocr_router.py`：构造器 cb 参数生效（如 threshold=3 → 3 次失败熔断；cooldown 透传）
  - `tests/test_main_engine_selection.py`：`fallback_order` 配置被尊重（自定义顺序/未知 id 跳过/缺失用默认）；`circuit_breaker` 配置流入 router
- 跑 `python -m pytest tests/ -q`（重点 test_ocr_router / test_main_engine_selection / test_document_ocr / test_batch_isolation）
- 跑 `python scripts/regress_v2.py --sample` 快速回归（全量 ~14min 留给你决定是否跑）

## 6. 收尾
- CONTEXT.md 状态刷新（AGENTS.md 强制，M/L 级任务归档必须同步）
- 不 commit（未要求）