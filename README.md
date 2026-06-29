# 批量OCR处理系统 v2.0

## 简介

批量OCR处理系统是一个基于 **GLM-OCR + RapidOCR 双引擎**的文档识别工具。  
优先使用智谱 GLM-OCR（2亿token额度），本地 RapidOCR 兜底。  
支持 PDF/图片 → 文字识别 → AI校对翻译 → 多格式输出。

## 目录结构

```
D:\batch_ocr\
├── main.py                 命令行入口
├── gui.py                  GUI图形界面 (Tkinter)
├── start.bat               一键启动脚本 (Windows)
├── requirements.txt        Python依赖
├── config.yaml             配置文件
├── .env                    密钥 (GLM_API_KEY, DEEPSEEK_API_KEY)
├── .gitignore
│
├── core/                   核心引擎
│   ├── glm_ocr_adapter.py  GLM-OCR主力 (layout_parsing端点, 并发2)
│   ├── ocr_engine.py       RapidOCR本地引擎 (兜底)
│   ├── ocr_router.py       GLM优先 → RapidOCR兜底路由
│   ├── rate_limiter.py     并发控制 + QPM限速 (类级别信号量)
│   ├── preprocessor.py     图片增强 (CLAHE+二值化)
│   ├── text_utils.py       文本修复 (间距+标点)
│   ├── ai_processor.py     DeepSeek校对/翻译/润色
│   ├── quality.py          翻译质量评估
│   ├── glossary.py         术语表管理
│   ├── database.py         SQLite断点续跑
│   ├── scanner.py          文件扫描
│   ├── pdf_utils.py        PDF转图片
│   ├── pdf_embedder.py     可搜索PDF生成
│   ├── pdf_generator.py    重新排版PDF
│   ├── output_manager.py   多格式输出 (txt/docx/html)
│   ├── env_loader.py       加载.env
│   └── utils.py            工具函数
│
├── glossary/
│   └── default.yaml        术语表
│
├── tests/samples/          测试样本
├── docs/                   文档
└── workers/                预留
```

## OCR引擎架构

```
                 ┌──────────────┐
                 │  OCR Router  │  GLM优先策略
                 └──────┬───────┘
            ┌───────────┴───────────┐
            ▼                       ▼
    ┌───────────────┐     ┌─────────────────┐
    │   GLM-OCR     │     │   RapidOCR      │
    │ layout_parsing│     │   onnxruntime   │
    │ 端点           │     │   本地CPU       │
    │ 并发2, 2亿token│     │   无限次        │
    └───────┬───────┘     └────────┬────────┘
            │                      │
            ▼                      ▼
    ┌───────────────────────────────────────┐
    │         text + words (坐标)            │
    │         → 文本输出 + 可搜索PDF         │
    └───────────────────────────────────────┘
```

### 路由策略

1. **GLM可用** → 直接调 GLM-OCR（layout_parsing端点，143 token/页），RapidOCR不参与
2. **GLM 429限流** → 自动冷静期（30s→60s→120s→...），本页降级 RapidOCR
3. **GLM不可用**（无Key/冷静期中）→ 纯 RapidOCR

### 并发控制

- GLM-OCR 最大并发 **2**（智谱限制）
- RateLimiter 使用**类级别信号量**：多worker创建多个GLMOCREngine实例时共享同一个并发槽位
- 超过上限的请求自动排队等待

## API 接入

### GLM-OCR (智谱)

| 项目 | 值 |
|------|-----|
| 端点 | `https://open.bigmodel.cn/api/paas/v4/layout_parsing` |
| 模型 | `glm-ocr` |
| 额度 | 2亿 token |
| 并发 | 2 |
| 单页消耗 | ~143 token (一张图) |

### DeepSeek (AI校对翻译)

| 项目 | 值 |
|------|-----|
| 端点 | `https://api.deepseek.com/v1/chat/completions` |
| 模型 | `deepseek-chat` |

## 环境变量

```bash
# .env 文件
GLM_API_KEY=你的智谱API密钥
DEEPSEEK_API_KEY=你的DeepSeek密钥

# 可选覆盖
GLM_OCR_MODEL=glm-ocr       # OCR模型名
GLM_OCR_URL=...             # 自定义端点
```

## 使用方式

### 命令行

```bash
# 处理单个文件
python main.py --input document.pdf

# 处理文件夹 (递归)
python main.py --input ./pdfs --output ./result

# AI校对模式
python main.py --input document.pdf --ai proofread

# 翻译模式
python main.py --input document.pdf --ai translate

# 自动判断 (中文校对/英文翻译)
python main.py --input document.pdf --ai auto

# 强制重跑 (忽略缓存)
python main.py --input document.pdf --force

# 指定输出格式
python main.py --input document.pdf --formats txt,pdf,docx,report
```

### GUI

```bash
python gui.py
# 或双击 start.bat 选 [2]
```

### 一键启动

```bash
双击 start.bat
```

## 输出格式

| 格式 | 说明 |
|------|------|
| `.txt` | 纯文本 (默认) |
| `_searchable.pdf` | 可搜索PDF (文字层嵌入) |
| `_ai.md` | AI校对/翻译 Markdown |
| `_ai.docx` | AI校对/翻译 Word |
| `_report.html` | 可视化处理报告 |

所有输出在 `./output/` 下按类型分目录：`texts/`, `pdfs/`, `translations/`, `reports/`

## 优化要点

1. **PDF默认DPI 150**（之前300）：减少图片体积 → 减少GLM token消耗约75%
2. **GLM成功不调RapidOCR**：GLM返回的 `layout_details` 已含坐标，不再多余调用
3. **类级别并发信号量**：多worker共享同一个信号量，真实遵守并发上限
4. **Scanner跳过输出目录**：防止重复扫描 `output/` 里的PDF/text文件

## 开发

```bash
# 安装依赖
pip install -r requirements.txt

# 运行测试
python main.py --input tests/samples/scanned_english.png --output ./output
```
