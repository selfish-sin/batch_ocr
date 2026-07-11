# batch_ocr CONTEXT

> v4.5 | 2026-07-12 | 基于 codegraph 索引逐文件核对行号版
> v4.5 更新：`translate_batch` 重写为批量+缓存模式（仿 `proofread_batch`）；翻译/校订统一批量 40 页/批
> v4.4.1 更新：翻译只在 proofread 阶段「前置」执行；标准流程 `auto_translate` 自动检测外文；stages 不再被 flag 篡改
> v4.4 更新：新增 `--force-ocr`；自定义流程 stages 不被 `--translate`/`--noclean` 篡改
> v4.3 更新：拖拽改用 tkinterdnd2；资源记账（token/耗时/调用次数/兜底明细）；GUI「📊 用量」tab
> v4.2.2 更新：MD 输出目录改 `markdown/`（原 `translations/`）；proofread 环节不再用英文原文覆盖译文
> v4.2 更新：修复「假开关」、MD 输出断链、滚轮失效；新增「从缓存重输出」；接通 `config.yaml`
> 每个引用附行号，可直接跳转源码定位。行号基于本仓库当前工作区（main.py 1261L / gui.py 2624L 等）。

---

## 1. 一分钟速览

```
PDF/图片输入 → [①OCR识别] → [②翻译(可选)] → [③AI校订] → [④多格式输出]
                  ↑ GLM-OCR云端           ↑ Qwen-MT        ↑ DeepSeek 40页/批
                  └─ RapidOCR本地兜底      └─ 缺key→DeepSeek  └─ 评分+术语表

状态: SQLite WAL 断点续跑 | GUI: Tkinter subprocess → main.py CLI
入口: python main.py --input ./pdfs --output ./out
      start.bat → 选 GUI 或 CLI
```

---

## 2. 关键文件索引（精确到函数/行号）

### 根目录入口

| 文件 | 行数 | 核心内容（行号） | 何时读 |
|------|------|-----------------|--------|
| `main.py` | 1261 | `main()` L1001 / `run_workflow()` L665 / `run_recognize()` L160 / `_run_ai()` L419 / `run_output()` L596 / `_status()` L67 / `_skip_requested()` L29 / `_load_config()` L790 / `_find_card_by_slot()` L849 / `_print_usage_summary()` L893 | 改流程、加环节、调并发策略 |
| `gui.py` | 2624 | `BatchOCRGUI` L55 / `_run_process()` L765 / `_setup_dnd()` L517 / `_history_rerun()` L1090 / `_reoutput_from_cache()` L1161 / `_load_cards()` L1716 / `_sync_env_file()` L1765 / `_render_card_pools()` L1917 / `_build_usage_tab()` L1486 / `_on_mode_change()` L432 | 改界面、加控件、调 GUI↔CLI 交互 |
| `config.yaml` | 37 | 引擎开关、QPM、log级别、文件过滤 | 改默认参数 |
| `model_cards.json` | — | 模型槽位映射 `slots` + 卡片池 `visual_cards`/`text_cards` | 换模型、改端点 |
| `start.bat` | — | 启动菜单 | 不改 |

### core/ 引擎模块

| 文件 | 行数 | 核心内容（行号） | 何时读 |
|------|------|-----------------|--------|
| `glm_ocr_adapter.py` | 321 | `GLMOCREngine.__init__()` L31 → `ocr_image()` L136 调 layout_parsing 端点 / `_classify_error()` L91 错误分类 / `_record_429()` L74 冷却 / `_image_to_base64()` L305 | GLM API 异常、换模型端点 |
| `ocr_engine.py` | 129 | `RapidOCREngine` → `ocr_image()` L56 / `create_engine()` L35 工厂方法 | 本地 OCR 调参 |
| `ocr_router.py` | 123 | `OCREngineRouter.ocr_image()` L45 — GLM优先→RapidOCR兜底，失败携带 `fallback_reason` | 理解降级决策 |
| `rate_limiter.py` | 44 | `RateLimiter.__init__(qpm,max_concurrent)` L13 / `acquire()` L23 拿 Semaphore + 睡间隔 / `release()` L33 / `wait()` L37 | 调 QPM/并发 |
| `ai_processor.py` | 664 | `DeepSeekProcessor.__init__()` L28 → `process_text()` L78 逐段+缓存 / `proofread_batch()` L138 ^regex解析`===PAGE_N===` / `translate_batch()` L249（v4.5 批量+缓存） / `_call()` L502 / `engine_name` L46 判断 deepseek/qwen-mt | 改 prompt、调批量、翻译质量 |
| `quality.py` | 57 | `QualityAssessor.assess()` L12 — 长度比/中文占比/换行比 → 0-100 | 调评分权重 |
| `glossary.py` | 75 | `GlossaryManager.__init__()` L13 → `to_prompt_text()` L25 裁剪到2000字符 / `apply()` L64 后处理替换 | 加术语 |
| `database.py` | 561 | `Database.__init__()` L19 — WAL+Lock / `_create_tables()` L39 建7表 / `_migrate_tables()` L139 / `mark_stage()` L168 / `update_page_ai()` L358 / `add_usage_call()` L437 / `list_runs()` L485 | 改 schema、断点逻辑 |
| `scanner.py` | 116 | `scan_directory()` L19 递归+分号分隔+跳过output / `_is_valid_file()` L92 / `get_file_type()` L111 | 文件过滤逻辑 |
| `pdf_utils.py` | 206 | `pdf_to_images()` L102 生成器逐页 / `analyze_pdf_text_layer()` L57 判断需OCR / `extract_pdf_text_pages()` L26 抽文本层 / `get_pdf_page_count()` L15 | PDF渲染/内存 |
| `pdf_embedder.py` | 140 | `create_searchable_pdf()` L13 — 坐标缩放+透明度嵌入 / `verify_searchable_pdf()` L121 | 可搜索PDF故障 |
| `pdf_generator.py` | 175 | `generate_text_pdf()` L30 / `_find_chinese_font()` L14 宋体查找 | 排版样式/字体 |
| `output_manager.py` | 332 | `save_markdown_output()` L11 优先GLM原始md / `save_ai_markdown()` L96 / `save_ai_docx()` L121 / `generate_html_report()` L248 | 输出格式/样式 |
| `preprocessor.py` | 191 | `preprocess_image()` L118 低质量增强 / `is_low_quality_image()` L165 | 图像预处理参数 |
| `text_utils.py` | 153 | `fix_ocr_spacing()` L9 合并"O C R"→"OCR" / `fix_ocr_punctuation()` L35 / `smart_segment()` L95 / `detect_language_mode()` L142 / `estimate_tokens()` L83 | OCR后处理 |
| `env_loader.py` | 29 | `load_env()` L10 加载.env到os.environ | 环境变量 |
| `utils.py` | 69 | `setup_logging()` L10 / `ensure_dir()` L46 / `Timer` L53 | 不改 |

---

## 3. 数据库 Schema（database.py L39-133）

```sql
-- files 表：文件级状态
CREATE TABLE files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT UNIQUE NOT NULL,
    filename TEXT NOT NULL,
    status TEXT DEFAULT 'pending',          -- pending/processing/done/error/skipped
    total_pages INTEGER DEFAULT 0,
    processed_pages INTEGER DEFAULT 0,
    output_text_path / output_pdf_path / output_docx_path / output_report_path TEXT,
    error_msg TEXT,
    stage_status TEXT DEFAULT '{}',          -- JSON: {"recognize":"done","proofread":"done",...}
    created_at / updated_at TIMESTAMP
);

-- pages 表：页面级OCR/AI结果
CREATE TABLE pages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER REFERENCES files(id),
    page_num INTEGER NOT NULL,
    ocr_status TEXT DEFAULT 'pending',       -- pending/retrying/done/error
    ocr_engine TEXT,                         -- "glm" | "rapid" | "pdf_text"
    ocr_text TEXT,                           -- 纯文本OCR结果
    ocr_md_text TEXT,                        -- GLM返回的Markdown原文
    ocr_words_json TEXT,                     -- 坐标JSON
    confidence REAL,
    proofread_text TEXT,                     -- 校订后文本（中文校订）
    translated_text TEXT,                    -- 翻译后文本（外文中译）
    quality_score REAL,
    error_msg TEXT,
    retry_count INTEGER DEFAULT 0,
    UNIQUE(file_id, page_num)
);

CREATE TABLE translation_memory (      -- 翻译记忆缓存（MD5去重）
    id, source_text, target_text, source_hash TEXT UNIQUE, quality_score, domain, created_at);
CREATE TABLE glm_usage (date TEXT PRIMARY KEY, count INTEGER DEFAULT 0);
CREATE TABLE usage_runs (              -- v4.3 每次运行一条
    run_id, started_at, finished_at, elapsed_sec, cli_args(JSON), stages(JSON),
    file_count, total_pages, status);  -- status: ok/partial/error
CREATE TABLE usage_calls (             -- v4.3 每次 API 调用一行
    id, run_id, file_id, page_num, engine, model, stage,
    prompt_tokens, completion_tokens, total_tokens, elapsed_sec, status, error_type, extra(JSON));
CREATE TABLE logs (id, file_id, level, message, created_at);
```

**关键方法**：
- `Database(path)` → `__init__` L19: 开启WAL, busy_timeout=5000, `_lock=threading.Lock()`
- `_exec(sql,params)` L31: 所有写操作走 Lock + autocommit
- `get_file(path)` → 查 files 表；`mark_stage(fid, stage, status)` L168 → UPDATE stage_status JSON
- `update_page_ai(fid, pn, proofread_text=, translated_text=, quality_score=)` L358 → 单页写回
- `add_translation_memory(src, tgt, hash, score, domain)` L378
- 资源记账：`start_run()` L398 / `finish_run()` L420 / `add_usage_call()` L437 / `add_usage_calls_batch()` L456 / `list_runs()` L485 / `get_run_calls()` L493 / `get_run_summary()` L501

---

## 4. 核心数据流（函数签名 + 行号）

### 4.1 完整处理管线

```
main() L1001                                   ── argparse → formats=set(args.formats.split(","))
  ├─ scan_directory(args.input) L1045          ── scanner.py L19, 递归+过滤扩展名+跳过output目录
  ├─ Database(output/batch_ocr.db) L1055       ── WAL模式
  ├─ RapidOCREngine / GLMOCREngine 初始化 L1062/L1068
  ├─ _find_card_by_slot(cards,"ocr","visual") L1071 ── 从 model_cards.json 取OCR槽位卡片
  ├─ OCREngineRouter(rapid, glm) L1082         ── 双引擎路由
  ├─ _find_card_by_slot(cards,"proofread","text") L1097
  │   DeepSeekProcessor(db, cards=prf_card) L1099 ── api_key/base_url/model 来自卡片
  ├─ _find_card_by_slot(cards,"translate","text") L1114
  │   ├─ api_key 非空 → DeepSeekProcessor(db, cards=trl_card) L1116 ── 走 Qwen-MT 端点
  │   └─ api_key 为空 → 尝试 .env 兜底；仍无 → translate_processor=None（跳过翻译）
  │
  └─ run_workflow(db, ocr, files, output_dir, stages, ai_processor,
                   translate_processor, clean_pdf, formats, force, workers,
                   force_ocr, auto_translate, noclean, batch_size) L665
      │
      └─ workers<=1 顺序 / workers>1 ThreadPoolExecutor(max_workers) ── 每文件 do(fp) 内按 stages 顺序调
          │
          ├─ [recognize] run_recognize() L160
          │   ├─ analyze_pdf_text_layer() 预检 L190   ── 可复制件直接抽文本层跳过OCR
          │   ├─ pdf_to_images() 生成器逐页     L242 pdf_utils.py
          │   ├─ preprocess_image() 低质量增强   L254 preprocessor.py
          │   ├─ ocr_router.ocr_image(image)    L45 ocr_router.py
          │   │   ├─ glm.ocr_image() → layout_parsing API  L136 glm_ocr_adapter.py
          │   │   └─ rapid.ocr_image() 兜底     ocr_engine.py L56
          │   ├─ detect_language_foreign() 语言检测 L141
          │   └─ db.update_page_ocr() → pages表
          │
          ├─ [translate] 仅自定义模式（auto_translate=False 时）L715
          │   └─ run_translate() L407 → _run_ai(translate_processor, mode="translate") → translate_batch() L249
          │
          ├─ [proofread] L731
          │   ├─ 若 auto_translate 且外文 → 先 run_translate()（前置翻译）L739
          │   └─ 若 ai_processor 且 not noclean → run_proofread() L746
          │       （= run_pre_proofread L400 → _run_ai(ai_processor, mode="proofread") L419）
          │       └─ proofread_batch(pages, mode) L138 ai_processor.py
          │           ├─ 先逐页查 translation_memory 缓存 MD5
          │           ├─ 未命中→ batch_size(默认40)页/批拼 prompt → _call(API) L502
          │           └─ regex解析 `===?PAGE[_\s]*(\d+)`  L222
          │
          └─ [output] run_output() L596
              ├─ 纯文本: texts/{name}.txt  (L608)
              ├─ [if "md" in formats] save_markdown_output()   L617 → markdown/{name}.md
              ├─ save_ai_markdown() L577 → markdown/{name}_ai.md（AI阶段跑完无条件写）
              ├─ [if "docx" in formats] save_ai_docx()         L578 → docx/{name}_ai.docx
              ├─ [if "pdf" in formats] create_searchable_pdf() L629 → pdfs/{name}_searchable.pdf
              ├─ [if clean_pdf] generate_text_pdf()            L638 → pdfs/{name}_clean.pdf
              └─ [if "report" in formats] generate_html_report() L646 → reports/{name}_report.html
```

### 4.2 GLM 调用细节（glm_ocr_adapter.py L136-289）

```python
def ocr_image(self, image) -> Dict:
    # 1. 检查 api_key → 无则返回 error_type="missing_api_key"
    # 2. 检查 cooldown (429冷却) → 在冷却期返回 error_type="cooldown"
    # 3. 图片→base64 (RGB→JPEG quality=90, 其他→PNG) L305 `_image_to_base64`
    # 4. POST {base_url}  payload={model, file:"data:image/...;base64,..."}
    #              headers={Authorization:"Bearer {key}"}
    # 5. limiter.acquire() → 等待 Semaphore 槽位 + QPM 间隔
    # 6. 成功: resp.json()["choices"][0]["message"]["content"] → 解析markdown+坐标
    #    失败: _classify_error(status_code, resp.text) L91
    #          ├─ status_code=="429" → _record_429() L74 → cooldown_until=now+30s
    #          ├─ "sensitive"/"违规"/"风险" → error_type="sensitive_content"
    #          ├─ timeout/connection → "network_error"
    #          └─ 5xx → "server_error"
    # 7. finally: limiter.release()
```

### 4.3 GUI→CLI 通信（gui.py L765-902）

```python
def _run_process(self):
    # 构建 cmd (L765-...):
    cmd = [sys.executable, main_py,
           "--input", input_path,
           "--output", output_path,
           "--workers", str(N),           # 默认1（来自 config.yaml batch.max_workers）
           "--stages", stages.join(","),  # 标准:"recognize,proofread,output"
           "--formats", formats.join(","),# ⚠️ 由复选框决定，MD默认不勾→不传
          ]
    if auto_translate: cmd.append("--auto-translate")   # 标准流程外文自动翻译
    if translate:      cmd.append("--translate")
    if not proofread:  cmd.append("--noclean")          # 仅停AI，不删proofread阶段
    if clean_pdf:      cmd.append("--clean-pdf")
    if force:          cmd.append("--force")
    if force_ocr:      cmd.append("--force-ocr")

    # subprocess L703:
    self.process = subprocess.Popen(cmd, stdout=PIPE, stderr=STDOUT,
                         text=True, encoding="utf-8", errors="replace",
                         env={**os.environ, PYTHONIOENCODING="utf-8"})
    # reader线程: for line in stdout → queue.put(line) → 主循环 queue.get(timeout) → _append_log()
```

### 4.4 跳过信号机制

```
GUI "跳过"按钮 → 创建 .skip_signal 文件 (项目根目录)
main.py:
  _skip_requested() L29 ── os.path.exists(SKIP_SIGNAL_FILE)
  _clear_skip_signal() L37 ── os.remove()
  在 process_file()/do() 中逐页循环 check → True 则跳过当前文件
```

---

## 5. 常见修改指南

### 加一种新输出格式
1. `core/output_manager.py` 加 `save_xxx_output()` 函数
2. `main.py` `run_output()` L596 加 `if "xxx" in formats:` 分支
3. `gui.py` 复选框 → `formats.append("xxx")`（见 `_build_cmd` L452 / 自定义面板）

### 换 AI 模型
1. 编辑 `model_cards.json`：改 `text_cards[].base_url` / `model_id`
2. 或通过 GUI 模型配置页改（gui.py `_sync_env_file()` L1765 写 .env）
3. 改 prompt：`ai_processor.py` `proofread()` L352 / `translate()` L421 / `proofread_batch()` L138 / `translate_batch()` L249

### 调 OCR 质量
- DPI: GLM 用 100, RapidOCR 用 150/200/300（硬编码在 run_recognize 内，见 L202-208，由引擎类型与页数决定）
- 预处理: `preprocessor.py` `preprocess_image()` L118 低质量增强（仅低质量图触发）
- config.yaml 的 `enhance_dpi`/`deskew`/`auto_rotate` **当前无效**（已删除，DPI 由引擎类型自动决定）

### 加翻译引擎（非 DeepSeek/Qwen）
1. `model_cards.json` → `text_cards[]` 加新卡片
2. 若 API 兼容 OpenAI 格式：直接复用 `DeepSeekProcessor`（改 base_url/model_id 即可，`engine_name` L46 按 base_url 启发式识别）
3. 若 API 不兼容：新建 adapter 类，修改 `main.py` import 和 L1114-1154 初始化逻辑

### 修复滚轮（主页面）
- 根因：`gui.py` 主内容区是 `Canvas` + `scroll_frame`，绑定在 `self.root.bind_all("<MouseWheel>", ...)` L206 `_on_canvas_mousewheel`，handler 内判断鼠标是否在日志区，是则放行 `return "break"`，否则滚动 canvas。

### 添加「从缓存重新输出」（历史 tab）
- 目标代码：`gui.py` `_reoutput_from_cache()` L1161 / `_reoutput_one()` L1233 — 进程内直调 core 输出函数
- 方案：遍历 `database.list_done_files()` → 查 `stage_status` 中 `recognize`/`proofread` 完成 → 列出可选格式 → 调用输出函数仅 output 环节

---

## 6. 所有坑点（逐行验证版）

| # | 坑 | 代码位置 | 表现 | 根因/解法 |
|---|-----|---------|------|----------|
| 1 | RapidOCR 线程不安全 | `ocr_engine.py` 单例 | 多线程偶发崩溃 | 每 worker 独立 `create_engine()` L35 |
| 2 | config.yaml `deskew`/`auto_rotate` 无效 | 已删除 | — | preprocessor 未实现，项已删 |
| 3 | `enhance_dpi` 被硬编码覆盖 | `main.py` run_recognize 内 | 改 config 不生效 | GLM=100, Rapid=150-300 硬编码，不读 config |
| 4 | PDF 排版文本溢出截断 | `pdf_generator.py` insert_textbox | 超长段尾部静默丢失 | PyMuPDF textbox 不自动分页 |
| 5 | 翻译记忆哈希未归一化 | `ai_processor.py` `_normalize_for_cache` L648 / `_hash` L663 | 相同段落前后空格导致缓存不命中 | 已加 `_normalize_for_cache` strip |
| 6 | GLM 429 全局冷却 | `glm_ocr_adapter.py` `_cooldown_until` L74 | 一文件429→全部暂停 | 实例级变量 |
| 7 | **MD 格式默认不输出** | `main.py` L1012 default=`"txt,pdf,report"` | GUI全默认跑完没有.md | 默认值不含md；GUI复选框也默认不勾 |
| 8 | **翻译槽位缺key静默回退** | `main.py` L1124-1138 | 选Qwen-MT但走DeepSeek | `api_key`为空→`.env`兜底，仍无→`translate_processor=None` |
| 9 | output目录被扫描 | `scanner.py` L19 | 处理完文件再次识别 | 已跳过 output 同名目录 |
| 10 | 分号文件名误拆 | `scanner.py` 多路径分隔 | "主编;Wolfgang.pdf"→两个 | 已做 Path.exists() 兜底 |
| 11 | 大PDF渲染OOM | `pdf_utils.py` L102 | >500MB PDF崩溃 | 生成器逐页，大页(>50MP)切4块 |
| 12 | 校对尾批 PAGE 标记解析错位 | `ai_processor.py` L222 regex | 最后一批丢页 | regex `===PAGE_N===` 匹配不足时兜底原文 |
| 13 | **GUI主页面滚轮不响应** | `gui.py` 主Frame布局 | 文件列表长了滚不动 | Canvas+Scrollbar + root.bind_all |
| 14 | **历史tab"重新处理"是假的** | `gui.py` L1090 | 以为重新输出实则重跑全流程 | v4.2 已加"从缓存重输出"（`_reoutput_from_cache` L1161） |
| 15 | **标准流程不翻译** | `main.py` L1007/L1158 | 外文PDF不翻译 | v4.4.1 起标准流程加 `--auto-translate` 由 proofread 前置翻译 |
| 16 | stages 被 flag 篡改 | `main.py` L1158 | 自定义stages顺序被覆盖 | v4.4 起 flag 只控制AI，不再插入/删除 stage |

---

## 7. CLI 完整参考

```bash
# 标准流程（识别+校订+输出txt/pdf/report）；外文自动翻译需 --auto-translate
python main.py --input ./pdfs --output ./out --auto-translate

# 自定义：识别→翻译→校订→输出（GUI自定义模式由stages决定）
python main.py --input ./pdfs --output ./out \
    --stages recognize,translate,proofread,output

# 只输出 MD（需显式指定，默认不含md）
python main.py --input ./pdfs --output ./out --formats txt,md,pdf,report

# 强制硬识别（跳过PDF可复制文本层）
python main.py --input ./pdfs --output ./out --force-ocr

# 排版PDF + 并发 + 批量大小
python main.py --input ./pdfs --output ./out \
    --stages recognize,proofread,output \
    --formats txt,md,docx,report \
    --clean-pdf --workers 2 --batch-size 40 --force
```

**参数说明**：
- `--stages`: recognize / translate / proofread / output（逗号分隔，默认 `recognize,proofread,output`）。stages 列表=用户意图，flag 不篡改。
- `--formats`: txt / md / pdf / docx / report（默认 `txt,pdf,report` ⚠️不含md）
- `--workers`: 同时处理文件数（默认读 config.yaml `batch.max_workers`，建议≤2防内存）
- `--auto-translate`: 标准流程专用，自动检测外文并翻译（翻译在 proofread 阶段前置执行）
- `--translate`: 强制启用翻译（自定义模式用户已勾选时等同于把 translate 放进 stages）
- `--noclean`: 关闭文字校订 AI 处理器（保留 proofread 环节，仅停 AI）
- `--force-ocr`: 强制硬识别，跳过可复制文本层
- `--clean-pdf`: 额外生成重排版PDF
- `--force`: 忽略缓存重新处理
- `--batch-size`: 校订/翻译每批页数（默认40，128K模型建议5-10）

---

## 8. 模型槽位机制

```
model_cards.json:
{
  "slots": {"ocr": "glm-ocr", "proofread": "deepseek", "translate": "qwen-mt"},
  "visual_cards": [{"id": "glm-ocr", "api_key": "...", ...}],
  "text_cards":   [{"id": "deepseek", "api_key": "...", ...},
                   {"id": "qwen-mt",  "api_key": "", ...}]   ← api_key为空！
}

启动流程:
  main.py L1071: _find_card_by_slot(cards,"ocr","visual") → GLMOCREngine(...)
  main.py L1097: _find_card_by_slot(cards,"proofread","text") → DeepSeekProcessor(...)
  main.py L1114: _find_card_by_slot(cards,"translate","text") →
    if trl_card["api_key"]: DeepSeekProcessor(db, cards=trl_card)  # 走Qwen端点
    else:                   translate_processor = None（.env兜底后仍无）# ⚠️不再回退DeepSeek

GUI 同步:
  gui.py _sync_env_file() L1765 → 把当前槽位选用卡片的 api_key 写 .env
```

---

## 9. 环境变量

```bash
GLM_API_KEY=xxxxx                   # 智谱 GLM-OCR（必需）
GLM_OCR_MODEL=glm-ocr               # 可选
DEEPSEEK_API_KEY=sk-xxxxx           # DeepSeek 校订（必需）
DEEPSEEK_MODEL=deepseek-chat        # 可选
QWEN_MT_API_KEY=sk-xxxxx            # Qwen-MT翻译（可选，缺→翻译不可用）
QWEN_MT_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
QWEN_MT_MODEL=qwen-mt-plus
```
（也可在 GUI 模型配置页填写，由 `_sync_env_file()` L1765 写入 `.env`）

---

## 10. 输出目录结构

```
output/
├── batch_ocr.db                      # SQLite（核心，不可删否则丢缓存）
├── texts/{filename}.txt              # 原始OCR纯文本
├── markdown/{filename}.md            # 主 MD（按 translated>proofread>ocr_md>ocr_text 优先级）
├── markdown/{filename}_ai.md         # AI校订/翻译结果
├── docx/{filename}_ai.docx           # DOCX（仅formats含docx时生成）
├── pdfs/{filename}_searchable.pdf    # OCR文本层嵌入PDF
├── pdfs/{filename}_clean.pdf         # 重排版PDF（仅--clean-pdf）
├── reports/{filename}_report.html    # 可视化报告（仅formats含report时）
├── usage/{run_id}.md                  # 资源消耗报告（v4.3）
└── logs/batch_ocr.log                # 运行日志
```

---

## 11. 资源记账系统（v4.3，main.py L893 `_print_usage_summary`）

每次运行（一次 CLI / 一次 GUI「开始处理」）登记一条 `usage_runs`，每次 API 调用一行 `usage_calls`：

- **探测点**：`DeepSeekProcessor._call` L502、`GLMOCREngine.ocr_image` L136、`OCREngineRouter.ocr_image` L45 → 各自 `take_usage()` 取走累积账
- **写库**：`main.py` `_flush_ocr_usage` L76 / `_flush_ai_usage` L109 / `run_recognize` 结束 L373 / `_run_ai` 结束 L573 / `main()` 收尾 L1204
- **边界**：GLM/RapidOCR 不返 token，三列 NULL + `extra.no_token_info=true`；批量调用 `extra.batch_pages=N`；缓存命中不计入
- **GUI「📊 用量」tab**（`gui.py` `_build_usage_tab` L1486）：最近运行列表 + 按引擎聚合明细 + 失败/兜底前50条 + 打开/删除报告

---

## 12. 变更记录（v4.2 → v4.5）

- **v4.2**：接通 `config.yaml`（删假开关）；修复 MD 输出断链、主页面滚轮；新增「从缓存重输出」；翻译槽位缺 key 不再静默回退 DeepSeek。
- **v4.2.1**：MD 输出目录 `translations/` → `markdown/`（docx 同迁 `docx/`）；proofread 环节改为「有译文校订译文、无则校订原文」，MD 文本优先级 `translated > proofread > ocr_md > ocr_text`；None 防御 `(p.get(...) or "").strip()`。
- **v4.2.2**：资源记账（token/耗时/调用次数/兜底明细）→ `usage_runs`/`usage_calls` 两表 + CLI 末尾汇总 + `output/usage/{run_id}.md` + GUI「📊 用量」tab。
- **v4.3**：拖拽改用 tkinterdnd2（修复 Windows 原生钩子 GIL 崩溃）；拖拽路径转绝对路径；修复 `tli` 未初始化即使用。
- **v4.4**：新增 `--force-ocr`（强制硬识别，跳过可复制文本层）；自定义流程 stages 不再被 `--translate`/`--noclean` 篡改（flag 只控制 AI 处理器，不增删 stage）。
- **v4.4.1**：翻译统一在 proofread 阶段「前置」执行；标准流程 `--auto-translate` 自动检测外文（中文跳过、外文先译后校）；删除 hidden auto-translate 与 stages auto-insert 旧逻辑。
- **v4.5**：`translate_batch` L249 重写为批量+缓存模式（仿 `proofread_batch`），校订/翻译统一 40 页/批，利用 `system/user` 拆分与翻译记忆缓存。

---

## 13. 补充文档

- `README.md` — 用户手册（安装、配置、CLI/GUI 用法、输出格式、FAQ）
- `glossary/default.yaml` — 术语表（YAML，GUI 术语表 tab 可编辑）
- `model_cards.json` — 模型卡片与槽位映射
- `config.yaml` — 引擎/批量/错误/日志配置
