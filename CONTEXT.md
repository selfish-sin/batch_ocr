# batch_ocr CONTEXT

> v5.0 | 2026-07-26 | 按 §7.3 规范重构；行号基于当前工作区（main.py 1070L / gui.py 2681L）
> v4.5 变更：translate_batch 批量+缓存；v4.4 变更：--force-ocr、stages 不被 flag 篡改
> 注意：AI 处理模块（ai_processor.py / quality.py / glossary.py）已移除，当前仅保留 OCR 识别 + Markdown 输出

---

## 1. 一分钟速览

```
PDF/图片输入 → [①OCR识别] → [②Markdown输出]
                  ↑ GLM / MinerU / PaddleOCR-VL / Rapid 主引擎
                  └─ 主引擎失败 → RapidOCR 页面级兜底 → PaddleOCR-VL 二次兜底

状态: SQLite WAL 断点续跑 | GUI: Tkinter 四tab（处理/历史/用量/模型配置）
入口: python main.py --input ./pdfs --output ./out
      start.bat → 选 GUI 或 CLI
      python server.py → FastAPI 异步任务 API (:8003)
```

**技术栈**：Python 3.12 + Tkinter (tkinterdnd2) + FastAPI (server.py) + SQLite WAL + PyMuPDF + RapidOCR | MinerU 环境: `D:\Games\MinerU\.venv`

---

## 2. 文件索引表

### 根目录入口

| 文件 | 行数 | 核心内容（行号） | 何时读 |
|------|------|-----------------|--------|
| `main.py` | 1070 | `main()` L901 / `run_workflow()` L458 / `run_recognize()` L122 / `run_output()` L431 / `_status()` L50 / `_skip_requested()` L16 / `_load_config()` L556 / `_resolve_ocr_card()` L615 / `_create_ocr_router()` L653 / `_print_usage_summary()` L800 | 改流程、加环节、调并发策略 |
| `gui.py` | 2681 | `BatchOCRGUI` L32 / `_build_ui()` L384 / `_build_main_tab()` L493 / `_run_process()` L911 / `_build_process_cmd()` L1019 / `_setup_dnd()` L699 / `_history_rerun()` L1345 / `_reoutput_from_cache()` L1406 / `_load_cards()` L1777 / `_sync_env_file()` L1846 / `_render_card_pools()` L1980 / `_build_usage_tab()` L1558 / `_build_model_tab()` L1891 / `_on_mode_change()` L639 | 改界面、加控件、调 GUI↔CLI 交互 |
| `server.py` | 202 | FastAPI 薄壳，`POST /api/jobs` 提交任务 / `GET /api/jobs/{id}` 查状态 / `GET /api/jobs/{id}/result` 取产物 | 改 API 服务、对接 Codex X |
| `config.yaml` | 39 | 引擎开关、QPM、log级别、文件过滤 | 改默认参数 |
| `model_cards.json` | — | 模型槽位映射 `slots` + 卡片池 `visual_cards`/`text_cards` | 换模型、改端点 |
| `start.bat` / `start.ps1` | — | 启动菜单 | 不改 |

### core/ 引擎模块

| 文件 | 行数 | 核心内容（行号） | 何时读 |
|------|------|-----------------|--------|
| `glm_ocr_adapter.py` | 321 | `GLMOCREngine.__init__()` L31 / `ocr_image()` L136 / `_classify_error()` L91 / `_record_429()` L74 / `_image_to_base64()` L305 | GLM API 异常、换模型端点 |
| `mineru_ocr_adapter.py` | — | `MinerUOCREngine.__init__()` L43 / `check_health()` L243 / `_start_service()` L258 / `_ensure_service()` L287 / `ocr_image()` L356 | MinerU 配置、自动启动、HTTP 调用 |
| `paddleocr_vl_adapter.py` | 457 | `PaddleOCRVLEngine` L48，通过隔离 llama-server 进程调用 PaddleOCR-VL GGUF 模型 | PaddleOCR-VL 配置、本地推理 |
| `paddleocr_vl_worker.py` | — | 隔离 Python 子进程 worker（避免 PaddleOCR 包污染主进程） | 改 worker 通信协议 |
| `ocr_engine.py` | 129 | `RapidOCREngine` → `ocr_image()` L56 / `create_engine()` L35 工厂方法 | 本地 OCR 调参 |
| `ocr_router.py` | — | `OCREngineRouter.get_recommended_dpi()` L73 / `take_usage()` L81 / `ocr_image()` L175 — 主引擎→RapidOCR→PaddleOCR-VL 兜底 | 理解降级决策 |
| `rate_limiter.py` | 44 | `RateLimiter.__init__(qpm,max_concurrent)` L13 / `acquire()` L23 / `release()` L33 | 调 QPM/并发 |
| `database.py` | 561 | `Database.__init__()` L19 WAL+Lock / `_create_tables()` L39 / `_migrate_tables()` L139 / `mark_stage()` L168 / `update_page_ai()` L358 / `add_usage_call()` L437 / `list_runs()` L485 | 改 schema、断点逻辑 |
| `scanner.py` | 116 | `scan_directory()` L19 递归+过滤 / `_is_valid_file()` L92 / `get_file_type()` L111 | 文件过滤逻辑 |
| `pdf_utils.py` | 206 | `pdf_to_images()` L102 生成器逐页 / `analyze_pdf_text_layer()` L57 / `extract_pdf_text_pages()` L26 | PDF渲染/内存 |
| `pdf_embedder.py` | 140 | `create_searchable_pdf()` L13 — OCR结果写回PDF不可见文本层 | 生成可搜索PDF |
| `pdf_generator.py` | 175 | `generate_text_pdf()` L30 — 根据OCR文本重新排版生成干净PDF | 生成出版级PDF |
| `output_manager.py` | 60 | `save_markdown_output()` L11 优先GLM原始md | Markdown输出样式 |
| `preprocessor.py` | 191 | `preprocess_image()` L118 低质量增强 / `is_low_quality_image()` L165 | 图像预处理参数 |
| `text_utils.py` | 153 | `fix_ocr_spacing()` L9 / `fix_ocr_punctuation()` L35 / `smart_segment()` L95 / `detect_language_mode()` L142 | OCR后处理 |
| `env_loader.py` | 29 | `load_env()` L10 加载.env到os.environ | 环境变量 |
| `utils.py` | 69 | `setup_logging()` L10 / `ensure_dir()` L46 / `Timer` L53 | 不改 |

---

## 3. 数据流/架构

```
main() L901 ── argparse；stages 仅 recognize/output
  ├─ scan_directory(args.input) ── 递归+过滤扩展名+跳过output目录
  ├─ Database(output/batch_ocr.db) ── WAL模式
  ├─ _resolve_ocr_card(cards,args.ocr_card) L615
  ├─ _create_ocr_router(ocr_eng_cfg,cards,args.ocr_card) L653
  │   ├─ card=glm-ocr → GLMOCREngine
  │   ├─ card=mineru → MinerUOCREngine
  │   ├─ card=paddleocr-vl → PaddleOCRVLEngine
  │   └─ card=rapid-ocr → RapidOCREngine
  └─ run_workflow(db, ocr, files, output_dir, stages, ...) L458
      └─ workers<=1 顺序 / workers>1 ThreadPoolExecutor
          ├─ [recognize] run_recognize() L122
          │   ├─ analyze_pdf_text_layer() 预检 → 可复制件直接抽文本层
          │   ├─ pdf_to_images() 生成器逐页
          │   ├─ preprocess_image() 低质量增强
          │   ├─ ocr_router.ocr_image(image)
          │   │   ├─ 主引擎（GLM/MinerU/PaddleOCR-VL/Rapid）
          │   │   └─ 失败 → RapidOCR 兜底 → PaddleOCR-VL 二次兜底
          │   └─ db.update_page_ocr() → pages表
          └─ [output] run_output() L431
              └─ save_markdown_output() → markdown/{name}.md

server.py (:8003) ── FastAPI 薄壳
  ├─ POST /api/jobs → 提交 OCR 任务（ThreadPoolExecutor 异步）
  ├─ GET /api/jobs/{id} → 查询状态
  └─ GET /api/jobs/{id}/result → 获取 Markdown 产物

GUI (gui.py) ── Tkinter subprocess → main.py CLI
  ├─ 处理 tab: 拖拽输入 + 参数配置 + 实时日志
  ├─ 历史 tab: 运行记录 + 从缓存重输出
  ├─ 用量 tab: 资源消耗统计
  └─ 模型配置 tab: 槽位选择 + 卡片编辑 + GPU/CUDA 状态面板
```

---

## 4. 启动与部署

```bash
# CLI 标准流程
python main.py --input ./pdfs --output ./out

# 强制硬识别（跳过PDF文本层）
python main.py --input ./pdfs --output ./out --force-ocr

# 指定 OCR 引擎
python main.py --input ./pdfs --output ./out --ocr-card mineru

# 并发 + 忽略缓存
python main.py --input ./pdfs --output ./out --workers 2 --force

# FastAPI 服务模式（供 Codex X 调用）
python server.py   # 监听 :8003

# GUI
python gui.py      # 或 start.bat 选 GUI
```

**端口**：server.py :8003 | MinerU 默认 :8000 | PaddleOCR-VL llama-server :8091

**环境变量**（`.env` 或 GUI 模型配置页填写）：

| 变量 | 用途 |
|------|------|
| `GLM_API_KEY` | 智谱 GLM-OCR（必需） |
| `DEEPSEEK_API_KEY` | DeepSeek（已无 AI 处理，历史遗留） |
| `QWEN_MT_API_KEY` / `QWEN_MT_BASE_URL` / `QWEN_MT_MODEL` | Qwen-MT（已无翻译，历史遗留） |

**MinerU 环境**：`D:\Games\MinerU\.venv`，服务不自动停止，释放显存用 `D:\Games\MinerU\释放内存.bat`

---

## 5. 坑点表

| # | 坑 | 表现 | 解法 |
|---|-----|------|------|
| 1 | RapidOCR 线程不安全 | 多线程偶发崩溃 | 每 worker 独立 `create_engine()` L35 |
| 2 | GLM 429 全局冷却 | 一文件429→全部暂停30s | 实例级 `_cooldown_until` |
| 3 | MinerU hybrid 依赖 `CUDA_PATH` | 服务 healthy 但任务 409 | adapter 对明确 missing CUDA_PATH 自动切 pipeline 并复用 |
| 4 | output目录被扫描 | 处理完文件再次识别 | scanner 已跳过 output 同名目录 |
| 5 | 分号文件名误拆 | "主编;Wolfgang.pdf"→两个 | 已做 Path.exists() 兜底 |
| 6 | 大PDF渲染OOM | >500MB PDF崩溃 | 生成器逐页，大页(>50MP)切4块 |
| 7 | GUI主页面滚轮不响应 | 文件列表长了滚不动 | Canvas+Scrollbar + root.bind_all |
| 8 | `run_recognize` 引用入口局部 `cfg` | `NameError: name 'cfg' is not defined` L242 | 改为参数 `ocr_workers` 由 `run_workflow` 透传，入口从 `cfg.batch.ocr_workers` 计算 |
| 9 | 历史tab"重新处理"是假的 | 以为重输出实则重跑全流程 | 已加"从缓存重输出" `_reoutput_from_cache` L1406 |
| 10 | PaddleOCR-VL 启动慢 | llama-server 加载 GGUF 需 60-300s | startup_timeout=300，GUI 启动时预启动 |
| 11 | config.yaml 旧假开关 | deskew/auto_rotate/enhance_dpi 无效 | 已删除，DPI 由引擎类型自动决定 |

---

## 6. 当前状态

- **已完成**：OCR 识别管线（GLM/MinerU/RapidOCR/PaddleOCR-VL 四引擎 + 降级路由）、Markdown 输出、GUI 四tab、资源记账、断点续跑、FastAPI 服务（server.py :8003）、PDF 文本层嵌入（pdf_embedder）、PDF 重排版生成（pdf_generator）
- **已移除**：AI 校订/翻译模块（ai_processor.py / quality.py / glossary.py）、术语表目录（glossary/）
- **正在做**：PaddleOCR-VL 本地引擎集成优化
- **下一步**：pdf_embedder / pdf_generator 接入 output 阶段作为可选输出格式

---

## 7. 已禁用/废弃功能

| 功能 | 状态 | 说明 |
|------|------|------|
| AI 校订 (`proofread`) | 已删除 | `ai_processor.py` 已移除，stages 不再支持 proofread |
| AI 翻译 (`translate`) | 已删除 | 同上，`--translate`/`--noclean` flag 已无效 |
| 术语表 (`glossary/`) | 已删除 | `glossary.py` + `glossary/default.yaml` 已移除 |
| 质量评分 (`quality.py`) | 已删除 | QualityAssessor 已移除 |
| config.yaml `deskew`/`auto_rotate`/`enhance_dpi` | 已删除 | 从未实现，v4.2 清理 |
| `DEEPSEEK_API_KEY` / `QWEN_MT_*` 环境变量 | 历史遗留 | 代码不再使用，.env 中可清理 |
| 输出格式 txt/pdf/report | 已废弃 | 当前仅支持 `--formats md` |

---

## 8. 数据库 Schema（database.py L39-133）

```sql
-- files 表：文件级状态
CREATE TABLE files (
    id INTEGER PRIMARY KEY, path TEXT UNIQUE, filename TEXT,
    status TEXT DEFAULT 'pending',  -- pending/processing/done/error/skipped
    total_pages INTEGER, processed_pages INTEGER, error_msg TEXT,
    stage_status TEXT DEFAULT '{}',  -- JSON: {"recognize":"done","output":"done"}
    created_at/updated_at TIMESTAMP);

-- pages 表：页面级OCR结果
CREATE TABLE pages (
    id INTEGER PRIMARY KEY, file_id INTEGER REFERENCES files(id),
    page_num INTEGER, ocr_status TEXT, ocr_engine TEXT,
    ocr_text TEXT, ocr_md_text TEXT, ocr_words_json TEXT,
    confidence REAL, proofread_text TEXT, translated_text TEXT,
    quality_score REAL, error_msg TEXT, retry_count INTEGER,
    UNIQUE(file_id, page_num));

-- 资源记账（v4.3）
CREATE TABLE usage_runs (run_id, started_at, finished_at, elapsed_sec, cli_args, stages, file_count, total_pages, status);
CREATE TABLE usage_calls (id, run_id, file_id, page_num, engine, model, stage, prompt_tokens, completion_tokens, total_tokens, elapsed_sec, status, error_type, extra);
-- 其他：translation_memory（历史遗留）、glm_usage、logs
```

---

## 9. 模型槽位机制

```
model_cards.json:
  "slots": {"ocr": "glm-ocr"}
  "visual_cards": [glm-ocr / mineru / rapid-ocr / paddleocr-vl]

启动流程:
  GUI → `--ocr-card <下拉框值>` → 严格查找 visual_cards
  CLI → 无 --ocr-card → 读取 slots.ocr → 严格查找
  找不到 → 配置错误退出

GUI 同步:
  _save_cards() L1834 → 持久化默认槽位
  _sync_env_file() L1846 → 同步 API Key 到 .env
  _build_process_cmd() L1019 → 本次运行使用实时选择
```

---

## 10. 输出目录结构

```
output/
├── batch_ocr.db          # SQLite（核心，不可删否则丢缓存）
├── markdown/{name}.md    # 唯一输出文件
├── usage/{run_id}.md     # 资源消耗报告
├── api_jobs/             # server.py 任务输出
└── logs/batch_ocr.log    # 运行日志
```
