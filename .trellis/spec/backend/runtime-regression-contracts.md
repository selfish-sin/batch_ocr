# 当前 CLI/Tkinter 运行回归契约

核对日期：2026-10-07。适用于现行 `main.py` + `core/`，具体问题记录见 `docs/quality-audit-2026-10-07.md`。这里记录已实现行为。

## 1. Scope / Trigger

修改 PDF 文本/OCR 分流、空白页维护、CLI/GUI 成品归属缓存、模型响应完整性、线程记账/熔断和本地冷启动时读取。

## 2. Signatures

- `extract_pdf_text_pages(pdf_path, min_chars=20) -> list[dict]`：元素有 `page_num`, `text`, `has_text`。
- `pdf_to_images(pdf_path, dpi=300, only_pages=None)`：逐次返回 `(page_num, ndarray)`，页码从1开始；单页渲染失败可能跳页。
- `_classify_pdf_pages(filepath, total_pages, force_ocr=False)`：返回 `(text_by_page, ocr_pages, reason, text_ratio, text_fallback)`。
- `repair_blank_error_pages(db, dpi=150)`：返回已修复的 `(file_id, page_num)` 列表。
- `run_recognize` 的 `force` 和 `force_ocr` 分别控制缓存重跑及硬识别；`run_output(..., force=False)` 只在 output=done、来源归属明确、页内容摘要及所有选中成品摘要一致时复用缓存。
- `output_target(output_dir, source, preferred=None)`：上下文管理器，返回 OutputTarget；`cached(pages, formats) -> bool`，`generate(pages, formats, options, progress_cb=None) -> dict`。
- `OCREngineRouter.share_worker_state(base)`：线程镜像共享账本与同主引擎熔断；`set_usage_context(file_id)` 切换线程归属，`take_usage() -> list[dict]` 原子 drain。
- `XiaomiOCREngine.available -> bool`（健康），`can_start -> bool`（可启动），`ensure_server() -> bool`（有界启动），`ocr_image(image) -> dict`（text/confidence/error_type）。

## 3. Contracts

- `has_text` 是直接走文本层的门槛，不能作为保存兜底文本的门槛。任何非空 text 都进入 text_fallback。
- 真空白页写 `done + blank_inferred`，不可见文字层短标题通过既有 `_blank_terminal_judge` 写 `pdf_text_fallback`，正文保留。
- 维护函数只处理限定的历史空结果错误页；按渲染器返回的真实页码写库。修复后仍有 pending/error 页，不可把全文件标 done。
- 重新进入识别或实际修复页时，output 标 pending；纯识别缓存命中保留已有 output 状态。即使只运行 recognize，下次 output 也必须生成新内容。
- 使用 `Database` 写接口；不直接修改生产 DB 来验证这些规则。
- CLI/GUI 的命名与发布共用 `core.output_identity.output_target`。普通名称被占用时追加规范化来源路径摘要；跨批次重跑保持同一名字。无归属旧成品不认作缓存、不覆盖。
- 输出目录 `.output-ownership/index.json` 为归属索引；同来源生成使用 OS 文件锁，索引分配/发布使用目录锁。EPUB 先在临时目录生成，所选格式全部产出才发布；成品逐个原子替换，摘要索引最后更新。失败或中断后摘要不一致必重新生成。

## 4. Validation & Error Matrix

| 条件 | 必须发生的行为 |
|---|---|
| 短文本 <20 字符 | 可以进入 OCR 队列，但兜底表有原文 |
| 第1页渲染失败或只渲染第2页 | 返回页码仍是2，不能 enumerate 重编号 |
| 渲染全白、文字层有短标题 | 保留标题正文，不写纯空白 |
| 修复一页但另一页 pending | recognize 不得恢复 done |
| `--force-ocr` 或失败页续跑改变正文 | 旧 output=done 失效，生成的新产物包含新正文 |
| 无需重识别的缓存命中 | 仍允许复用输出 |
| 不同路径同名/无归属旧成品占名 | 稳定后缀隔离，不覆盖 |
| output=done 但正文/成品摘要不同 | 重新生成 |
| length / 非 stop / 清洗后空正文 | truncated_response / invalid_response / empty_response，失败记账 |
| 多次 drain / 同线程换书 | 无丢失/重复，保留原 file_id 与 token |
| 半开探针在途 | 其他线程兜底，primary_ok=False |
| 本地健康=False，三资产齐备且自动启动 | 允许进入 ocr_image；失败有界兜底 |
| 启动失败 / 慢启动仍活着 | 30s 冷却 / 不重复创建子进程 |

## 5. Good / Base / Bad Cases

- Good：不可见 `Chapter One` 的真实 PDF，has_text=False，text_fallback 有标题，空白复判保住正文。
- Base：真空白目标页正常修复；已完成文件正常命中识别和输出缓存。
- Bad：DB 为新 OCR 正文但 Markdown 仍是旧正文；即使进程正常退出也属于失败。

## 6. Tests Required

`tests/test_recognize_logic.py`：真实 PDF 文本提取的短标题用例；维护时真实第2页/隐藏标题/pending页；强制OCR和失败页续跑后 DB、MD 一致；维护修复使 output 阶段失效。不得只 mock `_classify_pdf_pages` 证明短标题修复完成。

只测本地输出的用例须 patch `core.generation.pipeline.load_struct_layers` 为 `[]`、`load_outline_cache` 为 `None`，避免真实 LLM 与生产缓存影响断言；真实 LLM 测试要单独运行。

`tests/test_output_identity.py` 覆盖独立批次/同批次/GUI 命名一致、旧成品保留、正文与成品摘要失效、三格式发布、部分格式失败、跨进程分配和同来源并发生成。

Xiaomi 非流式响应必须有 `finish_reason=stop` 且正文为非空字符串（清洗后也非空）。`length` 为 `truncated_response`，其他/缺失结束标记为 `invalid_response`；残文不得进入正文或标成功。错误账本保留响应 token 和 finish_reason，由 router 有界兜底，不用同一 token 上限反复请求。`tests/test_xiaomi_engine.py` 用 mock HTTP 锁正常、截断、空、坏 JSON/结构及真实 router 降级。

线程镜像调用 `share_worker_state` 共用 `_UsageState`；take_usage 必须原地 clear 共享记录，不能换成新列表。Rapid 记录入队就绑定 file_id；带线程标签的引擎账本在切换文件上下文前 drain 并绑定旧 file_id。上下文切换/drain/本地入队同锁，同一引擎去重 drain。`tests/test_router_worker_state.py` 锁重复 flush、多书/多线程的归属、token 保留与无重复/丢失。

镜像使用同一主引擎时共用 `_CircuitState` 和锁；半开探针在途时 primary_ok=False，其余请求走兜底。成功关闭，服务失败重新打开，内容拒绝/空响应释放探针但不计引擎故障。独立 Rapid 实例不共用主引擎熔断状态。测试以 Event 阻塞真实调用入口，验证同时只放行一个探针。

本地模型 `available` 仅健康探测；Xiaomi `can_start` 仅检查 auto_start、exe/model/mmproj 和启动失败冷却（30s）。router 正常链、fallback-only 与入口可用性检查接受健康或可启动引擎，GUI 不触发加载。ensure_server 只拉一个子进程，失败有界等待后兜底；仍活着的慢启动进程不重复创建。Xiaomi 推理使用实例锁，即使作为云主引擎的 fallback 也串行。`tests/test_xiaomi_engine.py` 锁冷启动/禁用/缺资产/失败/健康复用/慢启动及并发请求；Popen 和 HTTP 完全打桩。

## 7. Wrong vs Correct

```python
# Wrong: has_text=False 的短标题被丢；enumerate 把元组当图片并重编号。
if item["has_text"]:
    text_fallback[item["page_num"]] = item["text"]
for pn, img in enumerate(pdf_to_images(path), start=1):
    pass

# Correct: 阈值只决定分流；直接使用实际页码与图像。
if (item.get("text") or "").strip():
    text_fallback[item["page_num"]] = item["text"]
for pn, img in pdf_to_images(path, only_pages=targets):
    result = _blank_terminal_judge(img, pn, text_fallback)
```
