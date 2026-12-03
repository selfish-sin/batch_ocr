# 完结后页级复核（VLM 抽10页，只出报告不改页）

## 背景

Jev 是块级判分，需要 bbox；当前 mineru / xf / somark / xiaomi / unisound 都不落 bbox，
块级抽查实际永远不会触发。改为**页级**：整页图 + 该页 OCR 文字一起交给通用视觉模型，
指出哪里对不上。不依赖 bbox，任何引擎出的书都能查。

## Goal

每本书输出完成后，默认抽 10 页做一次复核，产出报告，供人工判断这本书能不能用。
**绝不修改页面、状态或交付结论。**

## Requirements

1. 默认开启；`config.yaml -> ocr.page_review.enabled: false` 可关。
2. 抽页：只取正文页（≥200 字），全书等距取 10 页，结果可复现；封面/目录自然被过滤。
3. 判分模型：OpenAI 兼容 VLM。默认 TokenRhythm `mimo-v2.6-flash`，
   Key 走 `.env` 的 `TOKENRHYTHM_API_KEY`（不写进 config / model_cards）。
4. 提示词必须过滤格式噪声：脚注标记 `[^3]` ↔ ③、换行/空白、标点全半角不算错误；
   只报实质性的漏字/错字/多字/串行。
5. 报告落 `<output>/books/review/<stem>.md`；同书已有报告且未 force 时不重复花钱。
6. 事件 `[EVENT] page_review`：file / sampled / flagged / errors / cost / report /
   threshold_exceeded。
7. GUI：完成日志加一行；结算页显示本批汇总；超阈值才弹桌面通知（复用 book_review 通道）。
8. 失败隔离：缺 Key、网络错误、JSON 解析失败只记 WARNING；不影响交付、不写业务库。

## 非目标

- 不改页、不重识别、不阻断交付。
- 不替代 `quality_scan` 的重复行/残留标记检查。
- 不做逐块定位（无 bbox）。

## Acceptance Criteria

- [ ] 一本书跑完，`books/review/<stem>.md` 存在，且 `pages` / `files.status` 无任何变化。
- [ ] 关闭开关时零外部调用。
- [ ] 抽页、JSON 解析、阈值判断有单测。
- [ ] 单本 10 页成本 < ¥0.05（实测 ¥0.024）。
