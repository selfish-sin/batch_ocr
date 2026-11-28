# 硅基流动双 OCR 模型多场景选型对比 — PRD

## 需求
在硅基流动（SiliconFlow）上二选一：`deepseek-ai/DeepSeek-OCR` 与 `PaddlePaddle/PaddleOCR-VL-1.5`。用真实样本做多场景、多维度实测，结合 batch_ocr 项目既有引擎/路由/质量门经验，给出**唯一**选型结论（只允许选一个），供后续是否恢复硅基流动引擎的决策使用。

## 背景与约束
- 项目历史：2026-11-26 因 60s 读超时→冷却→熔断，硅基流动整条下线（见 CONTEXT.md 坑点 80、当前状态 11-26）。本次评测须回答「换模型后是否值得恢复」。
- 用户 Key（`sk-…`）只写 gitignored `.env`，不进任何 git 跟踪文件；`.env` 已有另一把 `SILICONFLOW_API_KEY`（尾号 jxzj），**不覆盖**，用独立变量名。
- 评测脚本只在 gitignore 目录落盘，不污染仓库；不改生产代码。
- 用户明确要求：注意读官网文档，文档里有很多**特殊要求**；要评估它们与**一般（通用）调用方式**的配合度。

## 官方特殊要求（来自硅基流动文档，须在评测中验证）
- DeepSeek-OCR：仅视觉输入、支持 PDF（URL 或 base64）；必须按场景用专用 prompt，例如 `<image>\n<|grounding|>Convert the document to markdown.`、`<image>\n<|grounding|>OCR this image.`、`Free OCR.`；视觉 token 按全局 1024×1024 + 局部 640×640 分块计费；上下文 8K。
- PaddleOCR-VL-1.5：官方推荐 `paddleocr doc_parser` CLI 或 `PaddleOCRVL(vl_rec_backend="vllm-server", vl_rec_server_url="https://api.siliconflow.cn/v1", vl_rec_api_model_name=…, vl_rec_api_key=…)` 客户端（文档写的是 `PaddleOCR-VL`，本任务模型名为 `PaddleOCR-VL-1.5`，须实测模型名接受度）；也支持标准 `/chat/completions` 通用路径；上下文 16K。
- 两模型均可通过 `https://api.siliconflow.cn/v1/chat/completions` 调用（OpenAI 兼容）。

## 样本（用户选「项目现有样本」）
1. 项目内真实书页提取图：`output/books/markdown/images/`（7714 张，真实书籍插图/地图/示意图）。
2. 用户真实书 PDF（与项目同类业务，有文本层可做 ground truth）：`宪法同一性`（38 页）、`哲学与神学的关系`（20 页）、`黄汉`（8 页）；PDF 文本层为对照基准。
3. 场景覆盖：密集中文正文、德/英混排术语、目录与标题层级、地图/示意图标注、表格页、低清扫描页、无文字页（负样本，测幻觉）。

## 验收标准
- [ ] 两模型在全部选定场景上跑完并落盘原始响应（含 usage/error），可复现。
- [ ] 报告含多维度量化表：字符准确率（对照 PDF 文本层）、结构/Markdown 还原、特殊标记泄漏（`<|ref|>`/`<|LOC|>`/`<|grounding|>`）、幻觉/复读、延迟（p50/p95）、失败率、token 用量。
- [ ] 报告含接入维度：是否走通用 `/chat/completions`、专用客户端/专用 prompt 依赖、与 `core/ocr_router.py` 质量门及 `core/openai_compat_ocr.py` 的契合度、超时/熔断风险。
- [ ] 明确写出**只能选一个**的结论与理由，并给出不建议另一个的具体场景证据。
- [ ] Key 未进任何 git 跟踪文件；提交前 `git diff` 检查敏感串。

## 不做项
- 不改生产代码、不加引擎卡片、不改配置（接入是选型后的独立任务）。
- 不做付费调用（两模型当前免费）；不测视频/音频模态。
- 不追求学术级 CER 基准，只做项目真实业务口径的对比。

## 影响范围
- 只影响后续「是否恢复硅基流动引擎」的决策；本次无生产代码变更。

## 风险与回滚
- 风险等级：M1（多维评测 + 跨模块判断 + 决策影响；无 API/schema/代码变更）。
- 风险：API Key 泄露 → 只写 `.env`，脚本从环境变量读，日志脱敏；评测消耗额度 → 样本量控制在数十页内。
- 回滚：评测产物全在 gitignore 目录，删除即回滚；无生产状态改动。
