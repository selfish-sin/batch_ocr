# 批量 OCR 处理系统

> 版本 v4.5 | 基于 GLM-OCR + RapidOCR 双引擎的文档识别 / AI 校订 / 翻译 / 多格式输出工具

## 1. 简介

批量 OCR 处理系统是一个 Python 工具，用于把扫描件 PDF、可复制 PDF、图片批量转换为结构化文本，并可选地进行 AI 校订与翻译，最终输出多种格式（纯文本、Markdown、可搜索 PDF、重排版 PDF、DOCX、HTML 报告）。

- **OCR 双引擎**：优先使用智谱 GLM-OCR（云端视觉模型，2 亿 token 额度），失败/限流时本地 RapidOCR 自动兜底。
- **AI 校订 / 翻译**：DeepSeek-chat 做文字校订，Qwen-MT-plus 做外文中译；支持术语表注入与翻译记忆缓存。
- **断点续跑**：SQLite（WAL 模式）记录每个文件、每个环节、每个页面的状态，崩溃后可恢复。
- **GUI + CLI**：Tkinter 图形界面（拖拽导入、实时进度、用量统计），也可纯命令行运行。

## 2. 功能特性

| 能力 | 说明 |
|------|------|
| 多格式输入 | PDF（扫描件/可复制）、JPG/JPEG/PNG/TIFF/TIF/BMP/WEBP |
| 双引擎 OCR | GLM-OCR 云端优先，RapidOCR 本地兜底，自动降级 |
| 文本层抽取 | 可复制 PDF 直接抽文本层跳过 OCR（可用 `--force-ocr` 强制硬识别） |
| AI 校订 | 修正 OCR 错字、标点、断行；支持跨页断句修复、NGram 防重复 |
| 外文中译 | 学术出版级翻译，术语表强制统一，脚注/编号保留 |
| 翻译记忆 | 段落 MD5 缓存，重复内容零 API 调用 |
| 多格式输出 | TXT / Markdown / 可搜索 PDF / 重排版 PDF / DOCX / HTML 报告 |
| 资源记账 | 每次运行统计各引擎 token、耗时、调用次数、失败/兜底明细 |
| 断点续跑 | 文件级 + 页面级状态跟踪，崩溃不丢进度 |
| 图形界面 | 拖拽导入、标准/自定义模式、术语表编辑、历史重输出、用量看板 |

## 3. 技术栈

| 层级 | 技术 | 用途 |
|------|------|------|
| GUI | Tkinter + tkinterdnd2 | 桌面界面，拖拽导入，实时进度 |
| OCR 引擎 | GLM-OCR（智谱云端） | 主力引擎，视觉模型，2 亿 token 额度 |
| OCR 兜底 | RapidOCR（本地 ONNX） | GLM 失败/限流时自动切换 |
| AI 校订/翻译 | DeepSeek-chat / Qwen-MT-plus | 批量校对、翻译，术语表注入 |
| PDF 渲染 | PyMuPDF（fitz） | PDF 转图片、文本层分析、重排版、可搜索 PDF 嵌入 |
| 图像处理 | PIL/Pillow + numpy | 预处理（CLAHE、去噪、自适应二值化） |
| 状态持久化 | SQLite（WAL 模式） | 断点续跑、环节状态、翻译记忆、资源记账 |
| 并发 | ThreadPoolExecutor | OCR/AI 多线程并行 |
| 配置 | YAML + .env | 引擎参数与 API 密钥分离 |

## 4. 系统架构

```
┌─────────────────────────────────────────────────────────────────────┐
│                           GUI (Tkinter)                             │
│  文件拖入 → 环节勾选 → 启动子进程 → queue消费stdout → 实时进度      │
└──────────────────────────────┬──────────────────────────────────────┘
                               │ subprocess.Popen
                               ▼
┌─────────────────────────────────────────────────────────────────────┐
│                         main.py (CLI入口)                            │
│  run_workflow()  ─── 文件级并行编排                                  │
│       │                                                             │
│       ├── run_recognize()  ── [环节①] 文本识别                       │
│       ├── run_translate()   ── [环节②] 翻译（自定义模式）            │
│       ├── run_proofread()   ── [环节③] 文字校订（可前置翻译）        │
│       └── run_output()      ── [环节④] 文档生成                      │
└──────────────────────────────┬──────────────────────────────────────┘
                               │
         ┌─────────────────────┼─────────────────────┐
         ▼                     ▼                     ▼
┌─────────────────┐  ┌──────────────────┐  ┌──────────────────┐
│  core/pdf_utils │  │  core/ocr_router │  │ core/ai_processor │
│ pdf_to_images() │─▶│ GLM-OCR(优先)    │  │ DeepSeek / Qwen   │
│ 100~300 DPI     │  │   ↓ 失败 ↓      │  │ 校对/翻译/润色   │
│ 分块渲染(>50MP) │  │ RapidOCR(兜底)   │  │ 翻译记忆缓存     │
└─────────────────┘  └──────────────────┘  └──────────────────┘
                               │
                     ┌─────────┴─────────┐
                     ▼                   ▼
          ┌─────────────────┐  ┌──────────────────┐
          │ core/database   │  │ core/output_*    │
          │ SQLite WAL模式  │  │ 可搜索PDF嵌入    │
          │ 断点续跑/记账   │  │ 排版PDF/MD/DOCX  │
          └─────────────────┘  └──────────────────┘
```

### 四大处理环节

1. **文本识别（OCR）**：PDF 先分析文本层（可复制件直接抽文本层跳过 OCR）；扫描件走 OCR——GLM 优先，RapidOCR 兜底。引擎感知 DPI（GLM 100，RapidOCR 150-300），超大页（>50MP）分块渲染防 OOM。
2. **翻译（Translate，可选）**：仅自定义模式把 `translate` 放入 stages；或标准流程用 `--auto-translate` 在 proofread 阶段前置翻译。Qwen-MT-plus 批量翻译，术语表强制统一。
3. **文字校订（Proofread）**：DeepSeek-chat 批量（默认 40 页/批）校对，修正 OCR 错误、跨页断句、NGram 防重复；外文文件先翻译再校订。
4. **文档生成（Output）**：TXT / Markdown / 可搜索 PDF / 重排版 PDF / DOCX / HTML 报告，可多选。

## 5. 安装与依赖

```bash
# 1. 安装依赖
pip install -r requirements.txt

# 2. 准备 API Key（见第 6 节）

# 3. 运行
python main.py --input ./pdfs --output ./out
# 或图形界面
python gui.py
# 或一键启动（Windows）
start.bat
```

> 依赖：rapidocr-onnxruntime、PyMuPDF、Pillow、numpy、PyYAML、openai、requests、python-docx、tkinterdnd2、tqdm 等（详见 `requirements.txt`）。

## 6. 配置

### 6.1 API Key（环境变量 / .env）

在 `.env` 文件（项目根目录）或系统环境变量中设置：

```bash
GLM_API_KEY=xxxxx                   # 智谱 GLM-OCR（必需）
DEEPSEEK_API_KEY=sk-xxxxx           # DeepSeek（校订，必需）
QWEN_MT_API_KEY=sk-xxxxx            # Qwen-MT 翻译（可选，缺→翻译不可用）
```

也可在 GUI「模型配置」页填写，保存时会同步写入 `.env`。

### 6.2 config.yaml（系统参数）

v4.2 起以下项均被代码真正读取：

```yaml
ocr:
  engines:
    rapid:
      enabled: true                  # false → 禁用 RapidOCR 本地兜底
      confidence_threshold: 0.0      # 单词置信度门槛，0 = 全保留
    glm:
      enabled: true                  # false → 禁用 GLM 云端 OCR
  preprocess:
    denoise: true                    # 低质量图是否做中值滤波去噪

batch:
  max_workers: 1                     # 默认并发文件数（CLI --workers 优先）
  file_filter:
    extensions: [".pdf", ".jpg", ".jpeg", ".png", ".tiff", ".tif", ".bmp", ".webp"]
    min_size: 0                      # KB
    max_size: 1024000                # KB（约 1GB）

error_handling:
  page_max_retries: 2                # 单页 OCR 失败重试次数
  report_failed_pages: true          # 失败/兜底页写入 HTML 报告

log:
  level: "INFO"                      # DEBUG / INFO / WARNING / ERROR
```

> 注意：`deskew` / `auto_rotate` / `enhance_dpi` 等旧项因未实现已删除；DPI 由引擎类型自动决定。

### 6.3 model_cards.json（模型卡片与槽位）

定义三个槽位（ocr / proofread / translate）分别指向 `visual_cards` / `text_cards` 中的卡片。换模型改这里（`base_url` / `model_id` / `api_key` / `extra.qpm`）。

## 7. 使用方式

### 7.1 图形界面（GUI）

```bash
python gui.py
# 或双击 start.bat 选 [2]
```

界面包含：主处理页（标准/自定义模式、拖拽区、环节勾选、实时日志）、术语表、历史记录（含「从缓存重新输出」）、模型配置、📊 用量。

### 7.2 命令行（CLI）

```bash
# 标准流程（识别+校订+输出 txt/pdf/report）；外文自动翻译需 --auto-translate
python main.py --input ./pdfs --output ./out --auto-translate

# 自定义：识别→翻译→校订→输出
python main.py --input ./pdfs --output ./out \
    --stages recognize,translate,proofread,output

# 只输出 MD（默认不含 md，需显式指定）
python main.py --input ./pdfs --output ./out --formats txt,md,pdf,report

# 强制硬识别（跳过PDF可复制文本层）
python main.py --input ./pdfs --output ./out --force-ocr

# 排版PDF + 并发 + 批量大小
python main.py --input ./pdfs --output ./out \
    --stages recognize,proofread,output \
    --formats txt,md,docx,report \
    --clean-pdf --workers 2 --batch-size 40 --force
```

### 7.3 CLI 参数说明

| 参数 | 说明 |
|------|------|
| `--input/-i` | 输入文件夹或文件（必需） |
| `--output/-o` | 输出目录（默认 `./output`） |
| `--workers/-w` | 并发文件数（默认读 config.yaml `batch.max_workers`，建议≤2） |
| `--stages` | recognize / translate / proofread / output（默认 `recognize,proofread,output`） |
| `--formats` | txt,md,pdf,docx,report（默认 `txt,pdf,report`，⚠️不含 md） |
| `--auto-translate` | 标准流程专用，自动检测外文并翻译（在 proofread 阶段前置执行） |
| `--translate` | 强制启用翻译（自定义模式等价于把 translate 放入 stages） |
| `--noclean` | 关闭文字校订 AI（保留 proofread 环节，仅停 AI） |
| `--force-ocr` | 强制硬识别，跳过可复制文本层 |
| `--clean-pdf` | 额外生成重排版 PDF |
| `--force` | 忽略缓存重新处理 |
| `--batch-size` | 校订/翻译每批页数（默认 40，128K 模型建议 5-10） |

## 8. 输出格式与目录结构

```
output/
├── batch_ocr.db                      # SQLite 状态库（不可删，否则丢缓存）
├── texts/{filename}.txt              # 原始 OCR 纯文本
├── markdown/{filename}.md            # 主 MD（译文优先）
├── markdown/{filename}_ai.md         # AI 校订/翻译结果
├── docx/{filename}_ai.docx           # DOCX（仅 formats 含 docx）
├── pdfs/{filename}_searchable.pdf    # 可搜索 PDF（文字层嵌入）
├── pdfs/{filename}_clean.pdf         # 重排版 PDF（仅 --clean-pdf）
├── reports/{filename}_report.html    # 可视化报告（仅 formats 含 report）
├── usage/{run_id}.md                  # 资源消耗报告
└── logs/batch_ocr.log                # 运行日志
```

Markdown 文本优先级：`translated_text`（外文中译）> `proofread_text`（中文校订）> `ocr_md_text`（GLM 原始）> `ocr_text`（纯文本兜底）。

## 9. 术语表

`glossary/default.yaml` 为 YAML 术语表，GUI「术语表」tab 可编辑；校订/翻译时自动注入提示词并做后处理替换。

## 10. 性能优化要点

1. **引擎感知 DPI**：GLM 100 DPI、RapidOCR 150-300 DPI，显著降低渲染内存与 GLM token 消耗。
2. **GLM 成功不调 RapidOCR**：GLM 返回已含坐标，不重复调用。
3. **批量校对/翻译**：默认 40 页/批，充分利用大模型上下文；翻译记忆缓存避免重复 API 调用。
4. **逐页生成器**：`pdf_to_images()` 一次只在内存保留 1 页；超大页（>50MP）分 4 块渲染。
5. **断点续跑**：文件级 + 页面级状态跟踪；SQLite WAL 崩溃不丢数据。
6. **资源记账**：每次运行统计各引擎 token/耗时/调用次数，便于成本核算。

## 11. 常见问题 / 故障排查

| 问题 | 可能原因 / 解决 |
|------|----------------|
| 跑完没有 `.md` 文件 | `--formats` 默认不含 `md`，显式加 `md` 或 GUI 勾选 Markdown |
| 外文 PDF 没翻译 | 标准流程需加 `--auto-translate`；自定义模式把 `translate` 放进 `--stages` |
| 选了 Qwen-MT 却没翻译 | 卡片 `api_key` 为空且无 `.env` 兜底 → 翻译不可用，检查 `QWEN_MT_API_KEY` |
| 主界面滚轮滚不动 | 已修复（Canvas+Scrollbar + 全局绑定）；若仍异常检查日志区 |
| GLM 偶发整批暂停 | 429 全局冷却（实例级），属设计；降低 QPM 或稍后重试 |
| 排版 PDF 尾部丢失 | `insert_textbox` 超长内容静默截断（已知问题，待修复） |
| RapidOCR 多线程崩溃 | 多线程应每 worker 独立 `create_engine()` |

## 12. 已知问题

| 问题 | 状态 |
|------|------|
| 排版 PDF 文本溢出静默截断 | 📝 待修复 |
| GLM 全局冷却一次 429 影响所有文件 | ⚠️ 设计合理，不可改 |
| 翻译记忆哈希旧版未归一化 | ✅ v4.5 已加 `_normalize_for_cache` |
| `config.yaml` 旧项（deskew/auto_rotate/enhance_dpi） | ✅ 已清理删除 |

## 13. 开发者参考

代码结构与函数级行号见 [`CONTEXT.md`](./CONTEXT.md)。
