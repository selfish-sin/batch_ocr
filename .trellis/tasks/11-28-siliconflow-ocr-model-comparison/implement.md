# 硅基流动双 OCR 模型多场景选型对比 — Implementation Plan

## 执行清单
1. [ ] 把用户 Key 写入 gitignored `.env` 的 `SILICONFLOW_EVAL_KEY`（不动已有 `SILICONFLOW_API_KEY`）→ 验证：`python -c "import os;print(os.getenv('SILICONFLOW_EVAL_KEY','')[-4:])"` 打尾 4 位。
2. [ ] 建 `_jobs/siliconflow_ocr_eval/`（gitignored），写 `prepare_samples.py`：从 3 本真实 PDF 用 fitz 渲染代表性页（正文/表格/目录/混排/低清/无字）为 PNG，抽取文本层写 `gt.json`；从 `output/books/markdown/images/` 挑 2 张真实书页图（地图/示意图）作定性样本。
3. [ ] 写 `run_eval.py`：逐样本逐模型调 `/chat/completions`，DeepSeek-OCR 走 `<|grounding|>Convert the document to markdown.` 与 `Free OCR.` 两种 prompt；PaddleOCR-VL-1.5 走通用 prompt；落 `results.jsonl`，超时 60s、重试 1 次、错误分类不裸抛。
4. [ ] 实跑两模型全部样本（控制总量 ≤ 30 次调用），核对 usage 与 error_type。
5. [ ] 写 `analyze.py`：按场景算 CER / 标记泄漏 / 结构还原 / 幻觉复读 / 延迟 p50,p95 / 失败率；产出 `report.md`，给出**唯一**选型结论 + 接缝证据。
6. [ ] 人工读几条原始输出复核判据（防「数字对但结论错」），必要时修正判定逻辑重跑分析。
7. [ ] 回写 `CONTEXT.md`（模型选型结论 + 坑点），归档任务并 commit（M1 强制 CONTEXT.md 同步）；提交前 `git diff` 查 Key 泄露。

## 验证命令
- `git check-ignore -v .env _jobs/siliconflow_ocr_eval/` → 确认被忽略。
- `python _jobs/siliconflow_ocr_eval/prepare_samples.py && python _jobs/siliconflow_ocr_eval/run_eval.py && python _jobs/siliconflow_ocr_eval/analyze.py`
- `git diff -- .env model_cards.json config.yaml | Select-String 'sk-'` → 无输出。
- `git status --short` → 仓库无新增生产文件。

## 切片清单
- 本任务为 M1 评测，无生产代码切片；步骤 1-7 顺序执行，每步产物落 gitignore 目录。
