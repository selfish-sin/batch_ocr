# 硅基流动双 OCR 模型多场景选型对比 — Design

## 架构（评测管线）
一次性脚本，放 gitignore 的 `_jobs/siliconflow_ocr_eval/`，不进仓库。

```
真实 PDF（fitz 渲染页 PNG + 文本层作 GT）
        │
        ├─ 场景切片：正文/表格/标题目录/德英混排/低清扫描/地图/无字负样本
        │
        ├─ 调用层：OpenAI 兼容 POST https://api.siliconflow.cn/v1/chat/completions
        │     ├─ DeepSeek-OCR: prompt = "<image>\n<|grounding|>Convert the document to markdown."
        │     │                （另测 "Free OCR." / 通用 "请识别文字" 以验证专用 prompt 依赖）
        │     └─ PaddleOCR-VL-1.5: 通用 "请提取文字与结构" + 官方客户端模型名对照
        │     图片：data:image/jpeg;base64,...（本地 PNG/JPG 统一编码）
        │
        ├─ 归一化层：剥 <|ref|>/<|LOC|>/<|grounding|> 方言标记（项目 strip_vl_marks 先例）
        │
        ├─ 判据层（纯函数）：
        │     ├─ 字符准确率：difflib.SequenceMatcher ratio（GT 文本层 vs 输出，去空白标点）
        │     ├─ 结构还原：标题/表格 markdown 关键字命中率
        │     ├─ 标记泄漏：正则统计残留特殊 token
        │     ├─ 幻觉/复读：is_repetition_loop 与「无字页出字」判定
        │     ├─ 延迟：per-scene elapsed，p50/p95
        │     └─ 稳定性：error_type 分布、失败率、usage tokens
        │
        └─ 落盘：results.jsonl（脱敏）+ report.md（多维表 + 唯一选型）
```

## 契约
- 输入：`_jobs/siliconflow_ocr_eval/samples/*.png` + `gt.json`（页→文本层）。
- 输出：`_jobs/siliconflow_ocr_eval/results.jsonl`、`report.md`。
- Key：脚本读 `SILICONFLOW_EVAL_KEY`（写进 gitignored `.env`），**不打印完整 Key**，日志只打尾 4 位。

## 关键决策（为什么这样设计）
1. **走通用 `/chat/completions` 作为主评测路径**：项目 `core/openai_compat_ocr.py` 已是 OpenAI 兼容逐页引擎，若新模型能直接套用则接入成本最低；PaddleOCR 官方 `PaddleOCRVL` 客户端作为对照路径单独验证（回答用户「特殊要求 vs 一般配合」）。
2. **用 PDF 文本层作 GT**：用户选「项目现有样本」，本机真实 PDF 带文本层，比人工标注客观；对扫描图场景则用项目 `output/books/markdown/images/` 真实书页图做定性观察。
3. **复用项目质量门判据**：幻觉/复读判定对齐 `core/ocr_router.py` 的 `assess_ocr_quality` / `is_repetition_loop` 口径，让评测结论能直接映射到项目实际表现。
4. **场景分层而非单一平均分**：项目实际是「云端主 + 本地兜底」混合链，选型看的是哪些场景能少走兜底，故按场景给分而非只看总分。

## 数据模型
- `gt.json`：`{"samples": [{"id","path","scene","gt_text","note"}]}`。
- `results.jsonl`：`{"model","sample_id","scene","prompt_mode","text","elapsed_sec","usage","error","error_type","markers":{"ref":n,"loc":n,"grounding":n},"cer","repetition","stamp"}`。

## 回滚形态
- 全部产物在 `_jobs/`（gitignored）；删目录即回滚。生产代码/配置零改动。

## 协作模式
- 单 Agent 串行：规划 → 实现脚本 → 实跑 → 分析 → 归档。不涉及前后端切片。
