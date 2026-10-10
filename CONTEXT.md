# batch_ocr CONTEXT

> 当前状态（2026-10-08 晚）：**架构转为「云端优先、本地兜底」**——`slots.ocr=mineru-ocr`，MinerU 云（文档级）作主引擎，**额度打满后失败页自动回落 `xiaomi-ocr → paddleocr → rapid-ocr` 本地链**（用户拍板）。同日三处优化：① **PaddleOCR 改懒启动**——`_warmup_local_engines` 只预热当主引擎的 paddle，worker 冷启动 8~82s 而它全历史仅 366 页，兜底位不再每批白付；真兜到时由 `ensure_ready()` 按需冷启。② **删混元权重** `vendor/models/hunyuan-ocr-1.5/`（实占 **3.7GB**，含 GGUF + 完整 HF 原始权重/dflash，比原记录 1.25GB 大得多）。③ **MinerU 额度口径更正（重要）**——计费单位是**文件份数不是页**：后台显示「今日解析文件数 / **5000**」，提交一次任务扣 1 份、与页数无关（实测 8 页书扣 1 份，20.6s 全部成功）。原代码按 `SUM(extra.batch_pages)` 聚合并写死「1000 页」，与后台完全对不上；已新增 `Database.get_mineru_daily_files`（COUNT 提交数）+ 单点常量 `gui.MINERU_DAILY_FILE_CAP=5000`，GUI/CLI 展示全部改按份数。**★另注：`GET /api/v4/quota` 返回的 `user_left_quota: 0` 是付费余额，免费用户恒为 0，不能用它判断 MinerU 能否使用**（曾据此误判为不可用）。
>
> 前次状态（2026-10-08）：**GLM-OCR 因额度耗尽彻底退役**，主引擎切本地 Xiaomi-OCR-0。删 `core/glm_ocr_adapter.py` + `tools/hyocr15_bench/glm_compare.py`、`model_cards.json` 摘 `glm-ocr` 卡、`config.yaml` 摘 `ocr.engines.glm`、`_DEFAULT_FALLBACK_ORDER` 改 `xiaomi-ocr → paddleocr → rapid-ocr`，main/gui 全链摘除；**附带修复**：质量门截断检测原先只对 GLM 生效，改为按 `OCREngineRouter._TRUNCATION_GATE_ENGINES`（glm/xiaomi/hunyuan）判定——小米同样把 confidence 写死 0.95、无词级明细，GLM 下线后这层防护本会跟着消失。router 的 `glm_engine` 构造参数与 `glm_error` 兼容别名**保留**（公共契约 + 历史记账行解读）。计划与依据见 `docs/xiaomi_ocr0_feasibility.md` §5.1 Phase 2。

> 前次状态（2026-10-07）：质量审计的四项后续缺陷均已修复：跨批次/GUI 输出归属与正文/成品摘要缓存校验、Xiaomi 截断响应拒绝及失败记账、线程镜像共享账本/文件上下文/熔断与半开单探针、本地兜底按需冷启动和推理串行。保留此前短 PDF 标题兜底、`--repair-blank` 修复及识别后输出缓存失效修复。证据、提交和验证边界见 `docs/quality-audit-2026-10-07.md`。

> 最近核对：2026-09-30（**Xiaomi-OCR-0 接入完成 + 资产收拢 + 链重排**：新增 `core/xiaomi_ocr_adapter.py` 取代 hunyuan-ocr；`_DEFAULT_FALLBACK_ORDER` 改为 `glm-ocr → xiaomi-ocr → paddleocr → rapid-ocr`；router 的 `hunyuan_engine` 泛化为 `local_server_engines` 列表（兼容别名保留）；**GUI 6 处按 `hunyuan-ocr` 硬编码改为数据驱动**（`_is_local_server_card` 按 `extra.local_server`）；**所有模型/运行时资产收进项目 `vendor/`**（7.4GB，.gitignore 排除，不再散落 `D:\tmp`）；`model_cards.json` 3 处 API Key 明文全部移入 `.env`（`api_key_env`，**其中 2 处已在 git 历史中，建议轮换**）。验证：全量 `pytest` **356 passed**；`scripts/smoke_xiaomi_engine.py` 端到端 PASS（primary=xiaomi，fallbacks=[glm,paddleocr,rapid]，单页 14.84s 含冷启动）。**GLM-OCR 未退役（现行使用中）**）；2026-09-30（**Xiaomi-OCR-0 Phase 0 完成**：外来模型已引入并验证——权重 1.66GB 落 `D:\tmp\xiaomiocr0\weights\`，自转 GGUF **Q8_0 795MB** + mmproj 197.7MB（转换+量化 44 秒），**现有 llama.cpp b10712 二进制直接可用**（转换脚本需 llama.cpp master，已克隆到 `D:\tmp\xiaomiocr0\llamacpp-src`）；实测单页：冷 4.37s / 热 2.72s、144.9 tok/s、显存仅 **+1.43GB**（hunyuan 为 2.1GB），输出质量优于 hunyuan（全角标点、原生圈码 ①②③，无需 `_normalize_circled` 修 LaTeX 残渣）。**代码尚未接入**——等用户给节点。详见 `docs/xiaomi_ocr0_feasibility.md` §0.5）；2026-09-30（**CUDA 环境固化**：实测确认本应用 `hunyuan-ocr` 引擎确实跑在 CUDA 上——生产同参启动 llama-server 后显存 1724→3999 MiB（+2.2GB）、进程出现在 nvidia-smi 计算进程表、实载 `nvcuda.dll`/`ggml-cuda.dll`/`cublas64_12.dll`；CUDA 源头 = `D:\tmp\hyocr15\llamacpp\rt\`（llama.cpp cu12.4 自带 CUDA 12 运行时，**本机无系统 CUDA Toolkit/nvcc**，属正常）；新增 `docs/CUDA_ENV.md`（环境地图 + 装新模型决策树 + 坑点）与 `scripts/cuda_report.ps1`（一键体检）。**重大坑点：`hunyuan_server.log` 里搜 `CUDA`/`offload`/`load_tensors` 全 0 命中，但 GPU 确实在用**——该 llama.cpp 构建不打印 device/load_tensors 行，**日志不能用来判断是否上了 GPU**，判据只能用显存增量或进程模块表；另发现 `D:\path` 的 `onnxruntime-gpu` 已被 CPU 包覆盖（`get_available_providers()` 只剩 CPU/Azure），RapidOCR 的 CUDA EP 当前是断的）；2026-09-18（两条排查：① 结构层「连接不上」= GUI 测试按钮 max_tokens=8 + 不透传 reasoning_effort 的正文恒空误报，另 hunyuan 送图漏 numpy 分支致 invalid_image——见坑点 29；② EPUB 整章降级为纯文本的根因=OCR 残留未闭合 HTML 标签 + 渲染层「一失败就整章降级」过粗暴，已补清洗 R12/R13 并加标签平衡抢救（全量 244 本降级清零），同时输出默认改为 MD+TXT——见坑点 30，GUI 默认格式见「配置」）；2026-09-16（UI 图标体系：全界面 emoji/字符符号换成 Segoe Fluent Icons 线性图标——页签/分区标题/按钮/状态/图例/结算页/日志内联字形，新增 core/ui_icons.py，见坑点 28；同日早先：模型配置页新增「OCR 精度」通用区：卡片级渲染 DPI 覆盖 + 送图编码质量/无损 PNG，模型通用、下一批次生效；卡片编辑对话框不再重建 extra 抹掉精度键）；2026-09-06（hy 卡「拉起服务」手动拉起按钮 + 卡片顺序提前 paddle，44fef1a；用户待办五项 GUI 人工走查确认全清）；2026-09-05（backlog 假成品+prompt 膨胀批次：硬交付线第三门→第四门（识别完整性）/ run_output+GUI 重输出空壳拒写 / evidence 候选行跳过目录页去重——针灸学中药学候选末页 18/21→43）；2026-09-05（管线优化批次：MinerU 多块并行 max_concurrent / 标题定位归一化行缓存 / assess_ocr_quality Counter / GUI 缓存重输出一次 generate）；2026-09-05（09-05 错误排查批次：日志带日期戳 / MinerU 成功写文件日志 / GLM 读超时不内部重试 / 半截 PDF 三防线落地 / fallback_order 键名归一化——坑点 27）；2026-08-28（GUI 批次完成效果改版：结算页快照化+完成记录入口 / 左右分栏结果面板 / MinerU 剩余行）；2026-08-27 两批优化（OCR 侧质量门推广全引擎 / MinerU 页质检 / 永久错误不重试；生成侧渲染前置过滤 / 降级缓存 TTL / 质检门换层重试——详见管线段与坑点 23/24；同日修复 MinerU 日额度聚合无参调用全废——坑点 25）

## 一分钟速览

批量 PDF/图片 OCR → Markdown / EPUB / TXT。正式流程：`recognize` + `output`。

```text
输入 -> scanner -> Database
              -> OCREngineRouter（GLM 云端 → Paddle 本地 → Rapid 兜底）
              -> run_output → core/generation/pipeline（六阶段）
              -> output/{markdown,epub,txt}/{name}.{md,epub,txt}
```

GUI 关窗收进系统托盘（后台继续），退出走托盘菜单「退出」（强杀全部子进程树）；桌面通知只发必须人工处理的事件（见坑点 18）。批处理干净完成后：导入栏自动清空（有失败/跳过则保留）、弹「批次完成」结算页（重新处理 / 一键重试未成功 / 打开输出目录，见坑点 21）；结算内容定格为 `settlement_snapshot` 快照，操作按钮行「完成记录」可随时重开（弹窗被关掉/挡住也不丢）；主界面「批次完成效果」区左=用户清单、右=批次完成结果（计数/交付判定/需复核明细/未成功/MinerU 剩余额度，实时刷新）；用户清单每行显示实时页级进度、头部计数按已完成/失败/跳过/剩余分开统计。窗口收托盘期间跑完的批次也会先恢复主窗口再弹结算页（2026-08-24 改，原收托盘不弹窗）。

## 引擎档位（v2 现状）

| 档位 | 引擎 | 默认 | 说明 |
|---|---|---|---|
| **高·文档级** | **MinerU 云（mineru-ocr 卡）** | **是（主引擎）** | mineru.net v4 API，整 PDF 上传按页回填 md；**免费 5000 份文件/天（★按文件计费，不是按页——提交一次扣 1 份，与页数无关）**；单文件 ≤200MB、≤200 页（超限客户端切块）；卡 key 留空走 `MINERU_API_KEY`。**2026-10-08 起为默认主引擎**（`slots.ocr=mineru-ocr`）——云端质量优先（MinerU2.5-Pro OmniDocBench 95.75），**额度打满后失败页自动回落本地逐页链**。文档级引擎**不进逐页链**，故作主引擎时 `document_fallback` 自动为 None（不自我兜底）。实测：8 页书 20.6s、8/8 页全成功 |
| 高·本地 | Xiaomi-OCR-0（xiaomi-ocr 卡） | 兜底首选 | llama.cpp Q8_0，**资产在项目内 `vendor/`**（`vendor/llamacpp/` + `vendor/models/xiaomi-ocr-0/`），免 Key；服务端 `--image-min-tokens 1024`；llama-server 跟随宿主进程退出（零孤儿），批次开始预热（`ocr.engines.xiaomi.preheat` 可关）；GUI 卡片显示服务真实状态 + 「拉起服务」按钮（**数据驱动：`_is_local_server_card` 按 `extra.local_server` 判定**）。实测冷 4.4s / 热 2.7s 每页、显存 +1.43GB、输出全角标点+原生圈码；**Real5 抗干扰榜 95.24 第 1**（TeleOCR 该项无数据）、OmniDocBench 96.83、Wild 87.94。**MinerU 额度打满后的第一道接住者** |
| **中** | **PaddleOCR 经典** | 是 | 常驻 worker；非 VL；输出 MD。**2026-10-08 改懒启动**：worker 冷启动实测 8~82s，而它全历史仅处理 366 页；`_warmup_local_engines` 现**只预热当主引擎的 paddle**，兜底位不再白付启动开销（真兜到时由 `ensure_ready()` 按需冷启动） |
| 低 | RapidOCR | 兜底 | 进程内 ONNX，快 |
| 退役 | 本地 MinerU / PaddleOCR-VL / VLM-OCR / **HunyuanOCR-1.5** / **GLM-OCR** | — | **GLM-OCR 于 2026-10-08 因额度耗尽彻底卸载**：适配器 + 卡片 + 全链接线已删（git 可回溯），router 的 `glm_engine` 参数与 `glm_error` 别名保留供历史记账行解读。**HunyuanOCR-1.5 于 2026-10-08 连权重一并删除**（`vendor/models/hunyuan-ocr-1.5/`，**实占 3.7GB**——含 GGUF 与完整 HF 原始权重/dflash 子模型，比先前记录的 1.25GB 大得多）；它 09-30 即被 Xiaomi-OCR-0 取代、全历史仅处理 1 页、Real5 90.32 显著低于小米 95.24，回滚价值已尽。适配器文件 `core/hunyuan_ocr_adapter.py` 与其测试保留 |

Fallback（逐页）：`xiaomi-ocr → paddleocr → rapid-ocr`（默认；**MinerU 作主引擎时这条链就是额度耗尽后的本地接住路径**；顺序可配 `ocr.engines.fallback_order`，短键名自动归一化（坑点 27），**残留的 `glm` 短键仍会被归一化后按「未构建成功」跳过**；**文档级引擎 MinerU 不进此链**）。配了 `mineru.fallback: true`（默认，需 key）时**主引擎非 MinerU**（如 Xiaomi）单页失败/漏页 → 不直接掉 paddle/rapid → 循环后整批交 MinerU 文档级补漏 → 仍漏的页再走 paddle→rapid（router.ocr_fallback_only，坑点 16）；**MinerU 自己作主引擎时这条分支不生效**（`document_fallback=None`），失败页直接走上面的逐页链。**任意引擎**返回文本但明显乱码（替换符/控制符/单字符占比>60%/冷僻符号>15%，`assess_ocr_quality` 保守判）→ 视同单页失败——质量门纯文本分支对主/兜底各层全引擎生效（2026-08-27 推广），整链被拦返回 low_quality 失败页，MinerU 回填页质检不过不落库留给逐页兜底（坑点 23）；**带图截断检测按 `OCREngineRouter._TRUNCATION_GATE_ENGINES` 判定**（`{glm, xiaomi, hunyuan}`：这些 VL 引擎把 confidence 写死 0.95、无词级明细，短输出常是截断而非合法章题页；paddle/rapid 有词级 confidence 故不做，误伤代价是白烧补漏额度）。**永久错误**（missing_api_key/auth_error/quota_error）在**逐页**引擎上不重试立即断出交兜底（router 补漏标记透传 primary_error_type）；**MinerU 是文档级引擎不走这条路**，它靠自身冷却机制处理——`quota_error` 触发长冷却到次日零点、`auth_error` 永久停摆（见下节「MinerU 使用策略」）。**MinerU 补漏只吃漏页额度**（fitz doc.select 只把漏页抽成临时 PDF 上传，漏 5 页花 5 页额度）；主引擎不健康（available=False 或熔断）→ **轮询等恢复**（每 2s 查 `primary_ok`，恢复即提前继续；上限 `ocr.document_fallback_wait_seconds` 默认 120s，**预计恢复超上限则不等待直接切**）→ 仍不可用才整本先走 MinerU。无 MinerU key → 不挂文档级兜底，失败页直接走 per-page 链。熔断参数可配（`ocr.circuit_breaker`：默认 5 次 / 30s 起步，**反复熔断冷却翻倍 30→60→120…封顶 `max_cooldown_seconds` 300s，成功归零**）。

## MinerU 使用策略（2026-10-08 确立）

```text
一本书 → 检出需 OCR 的页（PDF 文本层页跳过，不浪费额度）
     → 按 190 页/份切块（API 单文件 ≤200 页上限，留余量）
     → 每块 = 1 次任务提交 = 扣 1 份额度（★按文件计费，与该块页数无关）
     → MinerU 返回每页 md，成功页直接落库
     → 失败页留在 pnums → 走逐页链 xiaomi-ocr → paddleocr → rapid-ocr
```

- **额度成本**：8 页书 = 1 份；191 页 = 2 份；400 页 = 3 份；1000 页 = 6 份。
- **额度耗尽熔断**（10-08 修复）：`quota_error` 原先既不置 `_fatal_error` 也不冷却 → `available` 恒 True，**当天打满后每本书仍会白跑一次上传往返**（含 3 次重试 + 2/4/6s 退避）。现改为**长冷却到次日零点**：当天剩余书籍直接走本地链，次日 0 点自动恢复云端。
  - 不能用永久熔断：额度按自然日重置，永久停摆会让次日也不干活（与 `auth_error` 的区别）。
- **错误类型传递链**（同批修复）：`parse_pdf` 把块级异常写进 `errors` 时曾用 `unknown` 兜底非 `MinerUApiError`，且适配器用 `split(":")[0]` 取类型——而真实消息常含冒号（「上传失败 HTTP 429: rate limited」）会切出垃圾值，两者叠加导致 `quota_error` 永远到不了 `_mark_failure`。现改为：API 层保留真实 `error_type` 前缀（非 API 异常标 `internal_error`），适配器用 `split(":", 1)[0]` + `_KNOWN_ERROR_TYPES` 白名单校验后取用。
- **`config ocr.engines.mineru.fallback` 当前无实际作用**：MinerU 作主引擎时代码置 `document_fallback=None`（不自我兜底）。已在 config.yaml 加注释说明，仅为将来切回逐页主引擎时保留。
- **单文件 200MB 上限按体积自适应切块**（10-10 修复）：原先只按**页数**切（190 页/块），**不看体积**——云端对超限文件是硬拒（`task_failed: file size exceeds limit (200MB)`），白跑一次上传往返不说，整本直接判死。实测 253.8MB/112 页的高清扫描书整本 0 成功。现 `MinerUClient._extract_chunk` 在**上传前**量导出体积（`MAX_FILE_BYTES=200MB`），超了就**按页二分重切**（必要时递归到单页）；单页仍超限则明确报 `bad_request` 交逐页本地链兜底。同书实测：整块 253.8MB → 自动切成 123.7MB + 130.1MB 两块，112 页全覆盖、页码映射不错位。**别再把它当「按页数够了」的事**——扫描件页均体积方差极大，只能按体积切。
- **文档级引擎不得进逐页调用路径**（10-10 修复）：MinerU 的 `ocr_image` 只是占位（恒返回 `internal_error`「不走逐页 OCR」）。原先 router `ocr_image` 照调不误 → 文档级整本失败后，逐页循环每页一次**假失败** → 连续 5 次推爆熔断 → 30s→60s 冷却空转，整本几百页卡在「跳过主引擎/半开试探」里打转（日志刷屏 `from=mineru to=xiaomi error_type=circuit_breaker`）。现由引擎显式声明 `per_page_supported=False`（MinerUCloudEngine 已加），router 逐页路径据此直接跳过主引擎、**且不计入熔断**（结构上没这接口 ≠ 引擎故障），错误类型记 `document_level_only`。**不靠 `document_level` 推断**：文档级 ≠ 不能逐页（测试替身即反例），所以是独立标志位。
- **额度按「实际提交份数」记账，不是按 usage 条数**（10-10 修复）：usage 按**文档**记一条，而计费按**文件份数**——多块书、触发重试都会提交多份。原先 `COUNT(*)` 会把 190 页切 2 块的书记成 1 份（253MB 那本修复后正好命中）。现 `MinerUClient.submissions_this_call` 数每次真实上传（`parse_pdf` 开头归零、带锁自增），适配器写进 `extra.chunks`，`get_mineru_daily_files` 改 `SUM(json_extract(extra,'$.chunks'))`，老行/坏 JSON 回落 1 份（保守）。另：引擎不可用的早退分支一次 API 都没发，显式记 `chunks: 0`，否则虚高。
- **二分重切：一侧坏掉不能连坐另一侧**（10-10 修复）：`{**f(chunk[:mid]), **f(chunk[mid:])}` 这种写法在左边抛异常时**右边根本不执行**——一个超限单页就能让右半完全合规的页一次云端解析都没跑，整本书退回慢速逐页链。现两侧各自 try，成功的页并入 `ChunkPartialError.pages`（嵌套重切时逐级上抛并合并内层部分结果），`_merge` 只给「真的没拿到结果的页」记 error。
- **错误类型白名单必须与 `classify_llm_error` 对齐**（10-10 修复）：白名单漏了 `network_error`/`endpoint_error`/`sensitive_content`/`unknown_mineru_error`，这些会被改写成 `unknown` → `_mark_failure` 命中不了任何分支 → **网络故障零冷却，每本书都白跑一次完整上传往返才失败**。另给 `_mark_failure` 补 else 兜底告警，`cancelled`（用户中断）明确不冷却不永久停摆。
- **部分成功也必须止损**（10-10 修复）：多块书里块 1 成功、块 2 报 `quota_error`/`auth_error` 时，`ok=True` 走成功分支**根本不调 `_mark_failure`**——额度打满/Key 失效要等到「整本全灭」才被发现，当天剩下的书本本白跑上传往返。现 `_stop_types_in(errors)` 扫全量 errors，命中就熔断。
- **轮询超时不重试**（10-10 修复）：`timeout` 原先不在永久错误白名单里 → 3 次重试把单块最坏耗时放大到约 60 分钟且期间零进度输出。已等满 `task_timeout`（默认 1200s）再重试不划算，直接放弃该块退逐页链。
- **文档级长阻塞要接「跳过/停止」探针**（10-10 修复）：`ocr_document` 是一次无返回的长调用，逐页循环里的 `_skip_requested()` 够不着，用户点跳过时 GUI 看着像卡死。现 `MinerUClient(cancel_check=...)`（main 传 `_skip_requested`）在轮询循环里检查，命中抛 `MinerUCancelled`。
- **页码越界要报错，不能静默错位**（10-10 修复）：`page_idx` 解析不出来时原 `or 0` 会把全书块塌到第 0 页 → 「第 1 页 = 整本书正文、其余页空串」，每页都有内容、质量门还过得去，**静默产出一本错位的书**。现 `_parse_zip` 在「全部块都没有可解析 page_idx」时抛 `invalid_response`；`_extract_chunk` 校验返回页码是否越界（1 基/块外页会导致整体错位一页）也抛错。宁可整块退回逐页链，也不能交一本内容错位的书。
- **多块并行用 `as_completed` 而非 `pool.map`**（10-10 修复）：`map` 按输入顺序产出，快块结果要等最慢块结束才并进来——多块并行省时间的效果被慢块吃掉，表现上就是「整本卡住没动静」。



`pipeline.generate(output_dir, filename, pages, GenerateOptions, progress_cb) -> {md, txt, epub, report}` 是唯一入口（main.py `run_output` / GUI 缓存重输出 `_reoutput_one` / `save_markdown_output` / `save_txt_output` / `save_epub_output` / `save_epub_from_text|file` 全部走它——重输出多格式选中时**只 generate 一次**，md/txt/epub 从单次结果落盘；2026-09-05 优化，原逐格式各跑一次整管线）。

```
db 页记录
 → ① collect     _collect_page_blocks（沿用）+ 完整性预检（pending/error 计数）
 → ② page_polish 逐页选优（ocr_md_text > words重排 > ocr_text）+ 内容 hash（缓存 key）
 → ③ evidence    前40页宽松捞候选（宁滥勿缺，LLM 甄别；目录页候选跳过不与 toc_text 重复）
 → ④ llm_structure 查缓存 output/structure_cache/{hash}.json → miss 则多层 LLM cascade
                   → 严格 JSON → 【确定性质检门】→ 不过门带反馈重试 ≤2 → 仍不过降级
 → ⑤ assemble    锚点切章（校验与切章共用 match_title_in_pages）+ 字数守恒 ≥95%
 → ⑥ render      clean_publish_markdown 唯一出出口 → MD(TOC) + TXT(纯文本) + EPUB3 → epubcheck 0错0警
                  → 【硬交付线】四绿=pass 成品；不达标标「需复核」
```

- **结构模式**（report.structure_mode）：`llm`（质检门过）/ `no_chapters`（合法性核查过）/ `glm_headings`（降级，GLM ## 标题切）/ `single_chapter`（无任何结构，标「需复核」）。
- **兜底链（永远出书）**：LLM 全败 → GLM 页标题切章 → 整本一章；识别未完成页 → 「⚠️ 识别失败（页 N）」引用块 + 事件 `recognition_incomplete`。
- **缓存**：outline 缓存 key = `sha256(file_path + 每页(page_num, content_hash))`——re-OCR 后自动失效，纯重输出命中（二次零 LLM 调用，C2 有回归锁）。**降级结果也缓存**（2026-08-27）：条目带 degraded/degradation/gate_forced 字段，`polish.DEGRADED_CACHE_TTL_SEC`(6h) 内复用零 LLM、过期当 miss 给恢复后的 LLM 重试，正常条目永久有效（`outline_cache_usable` 单点判定；tests/generation/test_degraded_cache.py 锁三态）。
- **成品归属**（10-07）：CLI/GUI 共用 `core.output_identity.output_target`，来源规范化路径持久分配书名；占名时追加稳定摘要后缀。同来源生成与元数据写入受 OS 文件锁保护；EPUB 先暂存、选中格式全产出才发布。`output/.output-ownership/index.json` 记录来源、页指纹和各格式 SHA-256；output=done、指纹与成品均匹配才缓存。无归属旧成品保留，首次重生成另取名。索引损坏显式失败。
- **report dict** 不默认落盘，质量信息走前端日志（GUI `[EVENT]` 协议 + 标红）；CLI `--save-report` 可选落盘。

### 确定性质检门（core/generation/llm_structure.py quality_gate）

- no_chapters 合法性核查：LLM 判无章节但证据含目录页/结构词≥3 → 判定矛盾，强制重试（堵漏洞）。
- 命中率：outline 每条 title 须 norm 命中实际页行（排除目录页）；<60% 不合格，带反馈重问。
- 单调性：level≤2 page_hint 须单调不减；Sanity：章数 ∈[1,120]，总条目 ≤300。
- 起始层逐轮轮转（2026-08-27：`chat_json(prefer_layer=attempt)`，第 k 轮从 cascade 第 k 层先上——弱模型反复产出不合格 outline 时强层才有出场机会；providers 全败按一圈绕回）。重试 ≤2 仍不过 → 降级 + 报告记 degradation + 标「需人工复核」。

### 切章与守恒（core/generation/assemble.py）

- 锚点切章：章条目经 `match_title_in_pages`（与校验共用）找首个命中行；两行拆分标题（「第一章」+「绪论」）拼接再匹配；未命中条目内容归前章，**不造占位章**；首锚点前 → 前言章；`back_matter_start_hint` 须 ≥60% 页位才可信 + `_is_back_matter`（epub_generator 保留）命中点起 → 附录章。
- 切片语义：下一章锚点页的 [0,锚点行) 归前一章（锚点在行 0 时整页属下一章）。
- 守恒口径：分母 = 非错误、非空白、非目录页（宽松 ∪ LLM toc_pages）、非图表占位页的字符数；<95% 先把被跳过页追加进相邻章重算 → 仍不足尾章收编 → 仍 <95% 标「需复核」但照常出书。
- 无 outline：GLM 页 level≤2 标题切章（norm 去重）；再无 → 整本一章。

## 关键文件

| 文件 | 作用（何时读） |
|---|---|
| `core/generation/pipeline.py` | 六阶段编排 + GenerateOptions + 报告契约（改输出流程时读） |
| `core/generation/providers.py` | LLMLayer/LLMCascade 多层 LLM 级联 + load_struct_layers（配结构层/层降级逻辑） |
| `core/generation/llm_structure.py` | recover_structure + quality_gate + match_title_in_pages（结构恢复/质检门）；定位器带 `pb["_norm_lines"]` 行归一化懒缓存——质检门逐条目与切章逐锚点共用同一批页块，每行只归一化一次（2026-09-05） |
| `core/generation/evidence.py` | 前40页证据收集 + is_toc_page_loose（导入自 text_utils） |
| `core/generation/assemble.py` | 锚点切章 + 守恒 + delivery_verdict（硬交付线） |
| `core/generation/polish.py` | 逐页规整 + outline 缓存（compute_cache_key/load/save） |
| `core/generation/render.py` | render_markdown + render_txt + pack_epub + epubcheck 硬验收（render_txt 直出纯文本，不经 TOC/锚点） |
| `core/text_utils.py` | words_to_markdown / clean_publish_markdown（R1-R11 唯一清洗出口）/ inject_heading_anchors_and_toc / strip_markdown（TXT 去语法，纯文本输出专用）/ is_toc_page_loose / _merge_cross_page_paragraphs（旧结构规则已删） |
| `core/output_manager.py` | save_markdown_output + _collect_page_blocks（页面收集不变量） |
| `core/output_identity.py` | OutputTarget/output_target：CLI/GUI 成品归属、命名、锁、暂存发布及指纹缓存（改同名输出、缓存/并发生成/重输出时读） |
| `core/epub_generator.py` | 渲染打包段：_chapter_to_xhtml / _build_opf / _build_nav / _extract_sections / _wrap_poetry / _annotate_semantic_blocks / _CSS / save_epub_output|from_text|from_file（v2 均走 pipeline） |
| `core/epub_validator.py` | validate_epub：epubcheck 0错0警硬验收（ASCII 临时副本校验） |
| `core/mineru_api.py` | MinerU 云客户端：file-urls/batch 上传→轮询→ZIP→content_list 按页切分（≤200 页/块）；多块**并行**上传/轮询（`MinerUClient(max_concurrent)`，adapter 接线默认 2，2026-09-05——大书整本文档级不再串行叠加等待） |
| `core/mineru_cloud_adapter.py` | MinerUCloudEngine：文档级引擎（document_level），usage 按文档一条（extra.batch_pages） |
| `core/desktop_notify.py` | 托盘气泡通知（Shell_NotifyIconW NIF_INFO）+ Notifier 限流策略（改通知口径/样式时读） |
| `core/tray_icon.py` | pystray 托盘图标封装：菜单（显示/退出）、气泡 hwnd·uid、图标用项目 QQ_...ico（改托盘行为时读） |
| `core/ui_icons.py` | UI 图标渲染：取系统图标字体（Segoe Fluent Icons → MDL2 兜底）按主题色光栅化成 PhotoImage + 缓存，emoji→图标字形映射（`NAMES`/`EMOJI_TO_ICON`/`tk_icon`/`glyph`/`split_emoji`）；字体缺失 `available()` 为 False 时所有调用方退回纯文字（加图标/换图标/排查图标不显示时读，见坑点 28） |
| `core/single_instance.py` | 单实例锁：命名互斥体判重 + 命名事件唤起（重复点桌面图标 → 唤起已有进程，不另开） |
| `core/xiaomi_ocr_adapter.py` | **Xiaomi-OCR-0 本地引擎**：vendor 资产，`local_server=True`；available 只探健康，can_start 检 auto_start/三资产/失败冷却30s；ensure_server 防重复子进程；实例锁串行推理；finish_reason=length 拒绝残文且错误账本保留 token（改本地引擎/响应完整性/冷启动时读） |
| `scripts/smoke_xiaomi_engine.py` | Xiaomi-OCR-0 端到端冒烟：走 `main._create_ocr_router` 真实装配路径跑一页，打印 primary/fallback 链/路径存在性/耗时/输出头——换引擎后先跑它 |
| `core/ocr_router.py` | 引擎路由/降级、DPI、document_level、本地预热；两条逐页链接受健康或可启动引擎。share_worker_state 共用账本与同主引擎熔断；切换文件前绑定旧引擎记录，半开仅1个探针（改路由、并发记账/熔断/冷启动时读） |
| `gui.py` | Tkinter 主界面：用户清单/导入栏/结算页（`settlement_snapshot` 快照渲染 + 「完成记录」入口）、批次完成效果面板（`_refresh_result_panel`）、OCR 精度区（`_build_precision_section`/`_render_precision_section`/`_save_precision_settings`，模型通用，跟随 OCR 槽位）、图标体系（`_icon` / `_btn(icon=)` / `_section(icon=)` / `_caption` / `_inline_icon` / `_titled_box` / `_plain_btn` / `_add_tab`；日志 emoji 由 `_append_log` 按 `split_emoji` 分段打 `icon` tag 换字形）、批次完成态（改队列交互/结算页/导入栏自动清空/完成面板/精度设置/加图标时读） |
| `scripts/regress_v2.py` | §8 回归验收（108 本口径，K6 门槛） |
| `docs/CUDA_ENV.md` + `scripts/cuda_report.ps1` | **CUDA/GPU 环境地图 + 一键体检**：GPU/驱动、llama.cpp CUDA 后端与运行时位置、`vendor/models` 下各本地 VL 权重、4 个 Python 解释器各自 torch/onnxruntime/paddle 的 CUDA 状态、装新模型走哪条路（GGUF→llama.cpp / HF→哪个 CUDA venv / ONNX-gpu）、6GB 显存预算与坑点。**装新模型、排查「GPU 没生效」、换机器时先读它 + 跑 `scripts\cuda_report.ps1`，不要全盘乱找**。★脚本路径以 `$PSScriptRoot\..\vendor` 解析（10-08 修：此前写死已废弃的 `D:\tmp\hyocr15\llamacpp\rt`，导致每次误报"hunyuan-ocr 会不可用"）；**枚举 gguf 走 cmd 口径**，本机 PowerShell `Get-ChildItem -Filter *.gguf` 会静默漏目录 |
| `docs/xiaomi_ocr0_feasibility.md` + `docs/engine_retention_plan.md` | **引擎迁移预案（待执行，未改代码）**：① Xiaomi-OCR-0 接入评估（已核实 0.8B/Qwen3.5-VL、OmniDocBench 96.83、必须走 llama.cpp GGUF、改动点定位到行、GLM 退役面）；② PaddleOCR vs HunyuanOCR 留卸决策（实测全历史 hunyuan 仅 1 页 / paddleocr 365 页、显存互斥、每批次 20~105s 预热开销）。**换主引擎、退役 GLM-OCR/hunyuan、卸载引擎前必读** |
| `model_cards.json` | struct_cards（结构层）+ visual_cards |
| `config.yaml` | ocr.engines 档位 |
| `AGENT_WORKFLOW.md` | AI Agent 通用工作流规范（项目固化权威副本，AGENTS.md 顶部有摘要接线）——判定任务 S/M/L 分级、五阶段流程、COMMIT-DISCIPLINE、push 门禁时读 |
| `docs/quality-audit-2026-10-07.md` + `.trellis/spec/backend/runtime-regression-contracts.md` | 质量审计/已完成修复及当前回归契约（改文本兜底、输出归属、引擎响应、并发记账与冷启动时读） |
| `tests/test_output_identity.py` + `tests/test_xiaomi_engine.py` + `tests/test_router_worker_state.py` | 四项修复的离线回归与并发断言（改上述运行契约后读并跑） |

## 配置

- **结构层**（`model_cards.json → struct_cards.layers`，env 兜底 `STRUCT_LLM_*`）：有序多层 LLM，逐层降级。
  - L1 glm-5.2 / L2 deepseek-v4-flash（均 SenseNova `https://token.sensenova.cn/v1`，**两层共用同一 Key、互抢 rpm/tpm**，实测 429 `429003` 与 `insufficient_quota`）；L3 纪元律动 deepseek-flash（`https://tokenrhythm.studio/v1`，**该端点 `reasoning_effort` 只认 low/medium/high/xhigh/max，传 `none` 直接 400**，见坑点 29）。
  - **推理模型关思考**：接受 `none` 枚举的端点（GLM / SenseNova 系）必须显式 `reasoning_effort:"none"`，否则 token 全烧在 `reasoning_content`、正文恒空（坑点 7）；不接受的端点留空，靠 `max_tokens`（默认 8192）让思考跑完再出 JSON。
  - **Key 只存 .env（gitignored），绝不进 git 跟踪文件**。独立脚本必须先 `load_env()`，否则层判空全降级。
  - 未配层 → 降级出书（GLM 标题或整本一章），不假装成品。
- **引擎路由配置**（`config.yaml`）：`ocr.engines.fallback_order` 控制逐页 fallback 链顺序（默认 `xiaomi-ocr→paddleocr→rapid-ocr`，卡片 id；文档级引擎不进链；**残留的 `glm` 短键仍会归一化后按「未构建成功」跳过**，老配置不必手改）；`ocr.engines.xiaomi.{enabled,preheat}` 控制本地 Xiaomi-OCR-0（preheat=false 则批次开始不预热，按需拉起）；`ocr.circuit_breaker.{failure_threshold, cooldown_seconds, max_cooldown_seconds}` 控制熔断（默认 5 次 / 30s 起步，反复熔断冷却翻倍封顶 300s）；`ocr.document_fallback_wait_seconds`（默认 120s）控制主引擎冷却/熔断时等待恢复的上限；`ocr.quality_gate.enabled`（默认 true）控制 OCR 质量门——任一引擎输出被 `assess_ocr_quality` 判乱码即转失败走兜底（**纯文本分支全引擎生效**，含 paddle/rapid 主引擎与兜底各层、MinerU 回填页；带图截断检测按 `_TRUNCATION_GATE_ENGINES`（glm/xiaomi/hunyuan）判定；坑点 23，可关）。MinerU 日额度多处可见（**2026-10-08 起按「份文件」口径，单点常量 `gui.MINERU_DAILY_FILE_CAP=5000`，聚合用 `Database.get_mineru_daily_files`（COUNT 当日 mineru 提交数）**）：GUI 用量页右上角「今日 MinerU：N / 5,000 份」（已用视角）+ 结算页/主界面批次完成面板「MinerU 今日剩余：N / 5,000 份」（剩余视角 `mineru_quota_text(remaining=True)`，2026-08-28 加）+ 运行日志里 run_workflow 开始时的 `[额度]` 行与完成后的资源消耗汇总行（用户口径：写日志+结果页展示即可，不做更多专属 UI）。★旧方法 `get_mineru_daily_pages`（SUM `extra.batch_pages` = 页数）保留但**不再用于额度展示**——它统计的是「这份文件多少页」，不是计费单位，据此展示会与后台严重不符。★`GET /api/v4/quota` 的 `user_left_quota: 0` 是**付费余额**、免费用户恒为 0，**不能用来判断 MinerU 能否使用**。
- **默认输出格式**（gui.py 主界面与重输出面板的 `out_*_var`/`ro_*_var`）：默认勾选 **MD + TXT**，**EPUB 默认不勾**（2026-09-18 起——EPUB 章节遇畸形 XHTML 会整章降级为纯文本、丢格式，见坑点 30；需要 EPUB 时手动勾选）。CLI `--formats` 默认仍是 md。
- **GUI 行为**（`config.yaml` 的 `gui:` 段，gui.py `_load_gui_config` 读取，缺字段用内置默认）：`tray.{enabled, close_to_tray}`（默认开）——关窗=收进托盘后台继续，真正退出走托盘菜单「退出」；`notifications.{enabled, min_interval_seconds}`（默认开，同类 10s 限流）——通知口径见坑点 18。
- **OCR 精度**（`model_cards.json` 卡片 `extra`，GUI 模型配置页工作槽位正下方「OCR 精度」区，**模型通用**——自动作用于当前选中的 OCR 引擎卡片）：`render_dpi`（0/缺失 = 引擎内置默认；>0 显式覆盖，`main._inject_card_precision` 注入引擎实例，`OCREngineRouter.get_recommended_dpi` 优先读它——GLM/Hunyuan/Paddle/Rapid 全部适用）；`image_quality`（90~98，JPEG 质量，默认 95）与 `image_format`（`"png"` = 强制无损，体积约 3~5 倍）——仅对送图引擎 GLM / Hunyuan 生效（本地 Paddle/Rapid 直接读原图，MinerU 上传 PDF 原件，均不适用）。改完下一批次生效；卡片池副标题会显示覆盖摘要（`150 DPI · 无损 PNG`）。区里「自检送图规格」按钮零 API 调用：本机把样张（导入清单第一个文件第 1 页）按「当前设置 vs 引擎默认」各渲染+编码一次，列出像素/送图体积对照——参数生效点（fitz 渲染、PIL 编码）全在本机，对照差异即生效证据；注意混合 PDF 会把 OCR 页 DPI 压到 ≤144、已缓存页不重渲染（须勾「忽略缓存」/「强制 OCR」）。
- 向后兼容：缺字段不崩（C10 有测试）。

## CLI

```powershell
python main.py --input ./pdfs --output ./output
python main.py --input ./pdfs --output ./output --formats md,epub
python main.py --input ./pdfs --output ./output --formats md,epub,txt
python main.py --input ./pdfs --output ./output --ocr-card paddleocr
python main.py --input ./pdfs --output ./output --repair-blank   # 0.98 阈值复判空白页
python gui.py
```

`--formats`：`md`（默认）/ `epub` / `txt`，任意组合逗号分隔（如 `md,epub,txt`，CLI 已校验非法值）。输出：`output/markdown/{name}.md`、`output/epub/{name}.epub`、`output/txt/{name}.txt`。
`--stages`：`recognize,output`（默认），可只跑 output。`--force` 忽略缓存；`--force-ocr` 强制硬识别。报告落盘当前由 `GenerateOptions.save_report_path` 控制，CLI 没有 `--save-report` 参数。

## 坑点表（都有回归用例锁定，改相关代码前先看测试）

| # | 坑 | 对策 |
|---|---|---|
| 1 | 目录页三重排除口径 | 宽松判定（点引线≥2/目录头/「短条目+尾页码」第三特征）∪ LLM toc_pages ∪ 连续块补齐（≤2页空隙，限前40页）；质检门锚点匹配与 assemble 切章**共用同一匹配器**且排除目录页，否则全部章锚到目录页 |
| 2 | R9 伪链接必须在 R10 之后 | LaTeX 解包会把 `[6]$(p.139\backslash 165)$` 拼成 `[6](p.139 165)` 带空格 URL 死链（RSC-020/007）；R9 殿后兜 R10 产物 |
| 3 | `_strip_latex` 幂等 | `\epsilon_{\text{x}}` 嵌套花括号在命令剥壳后才变简单形态，须末尾再展开一次（adapter+输出层两遍清洗结果必须一致） |
| 4 | markdown 扩展禁用 attr_list | OCR/希腊字母残留花括号会被 `extra` 的 attr_list 变成 `<em epołoa="epołoa">` 非法属性（RSC-005）；用显式扩展列表 |
| 5 | epub 文件名/路径 | pack_epub 文件名 >60 字符截断+散列；输出必须 resolve 绝对路径（validate_epub 以 jar 目录为 cwd） |
| 6 | epubcheck 校验 | 一律 ASCII 临时副本校验（免疫中文长文件名） |
| 7 | 推理模型关思考 | OpenCode Zen free 系必须 `reasoning_effort:"none"`；glm-5.2 偶发 429（v4-flash 二层秒接）；OpenCode Go 端点 /zen/go/v1（gpt-5.6-luna 区域封锁不可用） |
| 8 | 切片语义 | 下一章锚点页 [0,锚点行) 归前一章；back_matter hint 必须 ≥60% 页位才可信，内容检测限书后半部 |
| 9 | 两行拼接过度匹配 | 仅当首行本身是标题短前缀（如「第一章」）才与下行拼接 |
| 10 | 单测隔离 | tests/test_epub_generator.py 用 `_NoStructLayers` mixin、tests/generation/test_render_report.py setUp patch；2026-10-07 补齐 `test_recognize_logic.OutputAndCacheTests` 与 `test_text_structure.OutputMarkdownTests` 的结构层/缓存隔离（HTTP 拦截验证零请求）。不隔离会打真实 LLM 且污染 output/structure_cache |
| 11 | 结构层 Key | 卡片留空字段从 STRUCT_LLM_* env 补齐；独立脚本先 load_env() |
| 12 | 章数 sanity | 质检门 LLM 大纲章数 ∈[1,120]；glm_headings 锚点来自 OCR 实页无幻觉风险，回归判据按页数放宽（680 页辞典 262 词条真实） |
| 13 | 识别未完成 | blank 0.98 终判 + engine="blank_inferred"；一次性修复函数改写历史 empty_ocr_text 错误页；GUI 批次前弹汇总。2026-10-07：维护函数直接解包 `pdf_to_images` 的 `(真实页码, ndarray)`（禁止再套 enumerate），只渲染目标页，复用 `_blank_terminal_judge` 保住不可见标题；仍有 pending 页不可标全书 done，修复后 output 标 pending |
| 14 | 批量静默丢书 | `run_recognize/run_output` 前置段（add_file/update_file_status 等）在各自 try 之外，WAL 锁竞争会抛；旧串行循环（PaddleOCR 单 worker 强制 workers=1）无 try/except，一本抛错即中断后续书且不入库→凭空消失（实测 6 本只做 3 本）。`run_workflow._safe_do` 兜底：隔离未捕获异常 + 尽力补 error 行 + 标失败，串行/并发两条路径共用（tests/test_batch_isolation.py 锁） |
| 15 | MinerU 云文档级 | 契约：`POST /api/v4/file-urls/batch`（JSON 拿预签名 PUT）→ `PUT` 原字节（无 Content-Type）→ 系统自动提交 → 轮询 `extract-results/batch/{batch_id}`；单文件 ≤200 页/200MB（client 按 190 页切块，fitz `doc.select` 只导需 OCR 页省额度；多块并行，`max_concurrent` 默认 2——2026-09-05）；按页切分用 `*_content_list_v2.json`（**每页一个块列表**，文本嵌 `content.paragraph_content[]`，页序即 0 基 page_idx）或 `*_content_list.json`（扁平带 page_idx）；页眉/页脚/页码块丢弃，API 水印横幅 `...... MinerU · API ......` 过滤（免费档偶发注入）。run_recognize 检测 `document_level` 走 `_document_ocr_pages`，空 md 页留给逐页兜底（blank 0.98 终判），全失败全部页走逐页；无 key 时主引擎落 paddle（tests/test_mineru_api.py + test_document_ocr.py 锁） |
| 16 | MinerU 文档级兜底 | `config ocr.engines.mineru.fallback`（**默认 true**，需 key）时：主引擎（GLM）**单页失败/漏页** → `ocr_image` 返回 `document_fallback_needed` 标记（不试 paddle/rapid 链，非熔断原因保留逐页重试），循环后 `_rescue_with_document_fallback` 整批走 `_document_ocr_pages` 补漏，仍漏的页 `_fallback_rescue_pages` 用 `ocr_fallback_only`（paddle→rapid）逐页补；**补漏省额度**：fitz `doc.select` 只把漏页抽成临时 PDF 上传（漏 N 页花 N 页额度，`extra.batch_pages` 记实际页数），不是整本；主引擎不健康（`available=False` 或熔断开）→ **轮询等恢复**（每 2s 查 `primary_ok`，`_wait_for_primary_recovery`；上限 `ocr.document_fallback_wait_seconds` 默认 120s，预计恢复超上限不等待直接切），恢复后 2.7 前用主引擎重试失败页（`_retry_pages_with_primary`），仍失败才整本/整批走 MinerU；熔断+document_fallback 时标记原因含 circuit_breaker、`_ocr_worker` 不重试；GLM 与 MinerU 同时挂 → 页 error 可见失败而非静默慢爬（tests/test_document_ocr.py + test_ocr_router.py 锁） |
| 17 | 多路径分隔符用 `\|` 不用 `;` | Windows 文件名**允许 `;`**（书名「作者;作者」常见，实测卷1/卷3 文件名含分号），GUI 曾用 `;` 连接多路径 + scanner 按 `;` 拆分 → 含分号文件名被切碎报「输入路径不存在」；改用 `\|`（Windows 文件名禁止 `\|`）做分隔（scanner.py + gui.py 全部 join/split，tests/test_scanner.py 锁）；CLI 手输多路径用 `\|` |
| 18 | 托盘/通知口径 | 关窗=收托盘（`root.withdraw()`，后台继续），真正退出只能走托盘菜单「退出」（`_quit_app`：taskkill 树 + `os._exit`）；气泡 `NIM_MODIFY` 必须用注册时同一 hWnd+uID（pystray 注册 uID=`id(icon)` 截断 32 位，core/tray_icon.py 暴露 hwnd/uid，core/desktop_notify.py 构造 NOTIFYICONDATAW）；通知**只发必须人工处理**的事件（批次完成/需复核 book_done review/识别未完整/llm_degraded 的 missing_api_key·auth_error·quota_error/批次异常退出），自动兜底（network、rate_limited、cooldown、逐页失败）不弹只进日志；`start.bat` 必须 `start "" wscript` 让 cmd 立即退出，否则黑窗挂全程；**任务栏/弹窗图标**用项目 `QQ_...ico`（gui.py `WINDOW_ICON_FILE`：`iconbitmap(path)` 设当前窗口 + `iconbitmap(default=path)` 让弹窗继承；tkinter getter 读不回路径属正常，用 WM_GETICON 验证）（tests/test_desktop_notify.py 锁） |
| 19 | 单实例 | `gui.py __main__` 先 `is_first_instance()`（命名互斥体 `Local\BatchOCR_SingleInstance`）：非首个 → `signal_show_window()` + `sys.exit(0)`；首个实例 `create_show_event()` + `root.after(300)` 轮询（core/single_instance.py），收到信号调 `_show_window()` 恢复并聚焦。注意：venv 的 `pythonw.exe` 是重定向器，会再拉起真解释器（一次启动两个进程属正常，别当双实例）；双实例冒烟按 `ExecutablePath=D:\path\pythonw.exe`（真解释器）计数（tests/test_single_instance.py 锁） |
| 20 | venv 依赖不完整（双 Python 环境） | 机器上有两套环境：系统 Python `D:\path`（包完整，有 markdown/fastapi/uvicorn）与项目 venv（07-12 建，**自创建起就没装过这三个**，与 requirements.txt 声明不符）。`gui.py` 用 pythonw 启动时子进程解释器 = 同目录 python.exe（gui.py:1900），即 **GUI 从哪套环境启动，OCR 就走哪套**。8-19 托盘上线切 `start.vbs`（venv pythonw）后，EPUB 批量挂 `No module named 'markdown'`（epub_generator.py:616 局部 import，md-only 不触发，所以温病学没暴露）。对策：venv 必须与 requirements.txt 同步（`venv\Scripts\python -m pip install -r requirements.txt`，2026-08-20 已补装）；epub_generator import 失败抛带修复命令的 RuntimeError（不再裸 ModuleNotFoundError）；`Database.add_file` 不再吞 INSERT 的 SQLITE_BUSY（重试 1 次仍失败上抛，`_safe_do` 记真实原因），否则返回 None → `fr["id"]` 崩成 'NoneType'（实测丢书） |
| 21 | 结算页/导入栏完成态 | 「批次完成」结算页（`_show_completion_summary`）**只在整批真正完成时弹**：触发点从 `_run_process` 每段子进程退出移到 `_finish` 干净完成分支（msg=="处理完成"），自动续跑不再中途弹；窗口此前不可见（收托盘 `_trayed` / 最小化 `iconic`）时先 `_restore_window` 恢复主窗口再弹（2026-08-24 改：原收托盘不弹窗，用户看不到结果；最小化时直接弹 transient+grab 模态窗会锁死输入，任务栏点图标唤不醒窗口，均实测）；弹窗加 lift+短时 topmost 保证前台可见；重试/重处理**路径取自任务清单 `_task_items`**（不是 input_var——导入栏可能已自动清空），`_retry_paths` 去重后写 input_var 再 `start()` 复用当前 GUI 设置；一键重试 = error+skipped（失败+跳过），`should_autoclear_import` 仅在两者皆 0 才自动清空导入栏（有失败保留便于重跑）；头部计数 `task_breakdown` 分 已完成/失败/跳过/剩余，不再把失败混算进"完成"（tests/test_task_list_state.py 锁）。**2026-08-27 补充（家族复发，用户实测「后台弹失败结算页 → 主窗再被最小化 → 任务栏/托盘都唤不醒，外观=闪退」）**：08-24 修复只覆盖『弹窗时刻先恢复』，没防『弹窗后用户再最小化』——transient+grab 与主窗 iconic 互锁依旧成立。三层对策：① 结算页**去掉 grab_set**（完成提示无需阻塞模态，transient+topmost 已够）；② 新增模块函数 `release_stuck_grab` + `_unstick_modal_grab` 每 2s 兜底看门狗：凡 grab 持有者不可见或主窗隐藏即强制 grab_release（模型卡片等其余 grab 弹窗同被覆盖；tests/test_modal_unstick.py 锁）；③ `_ask_main_thread` 后台弹询问框前先恢复主窗可见——原生 message 挂主窗，主窗隐藏时对话框不可见却仍在等应答，工作线程会静默等满 300s 超时、运行被无提示取消。**2026-08-27 增（结算页内容）**：交付判定 需复核 时，`book_done` review 事件把 书名/结构模式/守恒/章数/原因 收集进 `self._review_books`，结算页在「交付判定」行下逐本列出原因并附一句话处理建议（`_REVIEW_ADVICE`：LLM 结构失败→重跑/人工核章、守恒→核对缺页、epubcheck→改用 md/txt、识别未完成→重跑核缺页），上限显 5 本 + 省略——用户无需再翻日志找复核文件 |
| 22 | 08-24 事故链四件套 | ① **MinerU `task_failed` 不再一刀切不可重试**（`mineru_api._extract_chunk`）：报错含 "try again later"/"temporar"/"please retry" 等瞬时措辞 → 带退避重试（2s/4s/6s 最多 3 次），否则仍直接抛——否则云端抖一下 27 页整块被弃、退化成 paddle 逐页慢爬（08-23/24 实测）；② **`take_usage` 必须收集 `document_fallback`**（`ocr_router.take_usage` engines 加一项）——08-18 接入后 MinerU 云端用量从未落 usage_calls，想核对配额查无数据；③ **熔断只计真实基础设施错误**：`sensitive_content` 与 `empty_response`（返回200但正文空的软拒绝）不计入，内容拒绝≠引擎故障，否则敏感书一页接一页被拒瞬间打满熔断来回抖（30 次熔断/197 次探针）；④ **`add_file` INSERT 后 SELECT 落空要重试取回**、仍取不回上抛带诊断的 RuntimeError（不再返回 None 让 main.py:464 `fr["id"]` 崩整批——08-20 只修 INSERT 重试没修 SELECT 校验，08-24 复发 5 次）；GUI `_finish` 自动续跑前先 `_sync_task_items_with_db()` 对齐 db 状态（跳过已 done/error），否则子进程崩溃后视图滞后会把已 done 的书整批重跑（实测 512/514/515 processed>total）。另：`_status()` print 对子进程 stdout 管道写失败会抛 Errno 22，把已处理完的书误标 error（16 本一批，非 OCR 问题） |
| 23 | GLM 精度双缺口（低 DPI + 无质量门） | GLM 成功 confidence 写死 0.95 无真实质量信号，乱字页不报错 → 之前一路流进生成管线；且 GLM 主引擎页渲染仅 100 DPI（中文小五/六号字高 10~14px，错字率偏高）。对策：① DPI 100→150（A4≈1240×1754，低于 GLM 原生 ~2048 上限，token 约 2.25×，`get_recommended_dpi`）；② router 加 `assess_ocr_quality` 保守乱码检测（替换符/非法控制符/单内容字符占比>60%/超宽白名单冷僻符号>15%；<6 内容字符不判，防误伤章题/插图页），GLM 命中 → error_type `low_quality` 视同失败 → 走 MinerU 补漏/逐页链；③ **截断/漏识别检测**：`assess_ocr_quality(text, image)` 带图判定——页面暗像素密度 ∈[0.08,0.40]（正文页典型区间）但输出内容字符 <12 → `truncated_page`（GLM 常见失败是只识别出页首一小段，输出合法中文过得了字符门）；暗密度 <0.08（真稀疏页）或 >0.40（整页插图/照片）都不判；④ GLM 送图 JPEG q90→q95（锐利文字边缘压缩伪影明显减轻，体积约 +30%）；`low_quality` **计入熔断**（连续乱码=引擎质量问题，整本转文档级兜底；sensitive/empty 仍不计）；`config ocr.quality_gate.enabled` 可关（2026-08-26 上线时仅 GLM 生效）（tests/test_ocr_router.py 锁）。**2026-08-27 推广**：纯文本分支对全部引擎生效——paddle/rapid 主引擎、兜底各层（含 ocr_fallback_only 最后救援）都拦，rapid 主引擎直通语义保留（被拦转败记账 error 直接返回）；带图截断检测仍仅 GLM；MinerU 文档级回填页跑同款文本质检不过不落库（tests/test_ocr_router.py + test_document_ocr.py 回归锁）。**2026-10-08 随 GLM-OCR 退役改判**：截断检测的判定依据从来不是「引擎叫不叫 GLM」，而是「该引擎有没有真实质量信号」——Xiaomi-OCR-0 与 GLM 同样把 confidence 写死 0.95、不返词级明细（`core/xiaomi_ocr_adapter.py:476`），故这层防护若继续绑定 glm 会随主引擎下线一起消失；现改为类常量 `OCREngineRouter._TRUNCATION_GATE_ENGINES = {glm, xiaomi, hunyuan}`（glm/hunyuan 保留仅为历史回放兼容）。同日：永久错误（missing_api_key/auth_error/quota_error）不再吃满 max_retries 白烧调用，router 补漏标记透传 `primary_error_type`，worker 立即断出（PermanentErrorNoRetryTests 锁：wrapped 12→3 次调用） |
| 24 | 页池双重过滤，两道都不能删 | run_recognize 的页有两道防线：① `pdf_to_images(only_pages=set(pnums))` 在 fitz 层**渲染前**跳过文本层页/缓存命中页——混合 PDF 不再白渲染几百张 150 DPI 位图（主线程串行拉取时渲染就是吞吐上限）；② 主循环「pn∉pnums 则跳过」是双保险——非标准页源（如测试注入的全量迭代器）绕过源头过滤后，会重复 OCR 并**覆盖文档级分支已落库的页**。2026-08-27 实施 ① 时把 ② 当死分支误删，全量测试当场抓到（mineru 页被 fake-doc 覆盖），be8e62c 恢复。删任一道都会回归（tests/test_pdf_utils.py + tests/test_document_ocr.py 锁） |
| 25 | `_exec(sql, params=None)` 是「0 绑定」，SQL 带 ? 必炸 | `Database._exec` 的 `params=None` 分支走 `execute(sql)`（不带参数），SQL 里留有占位符即抛 ProgrammingError「Incorrect number of bindings supplied」（0 绑定 vs N 占位）；空元组 `()` 同样是 0 绑定，也炸。2026-08-27 `get_mineru_daily_pages` 无参分支传 `(day,) if day else None` → 三处生产调用（GUI 用量页 / run_workflow 开始前 `[额度]` 行 / 完成汇总行）全部抛错被 except 吞成 warning，额度永远查不出；测试全绿是因为只覆盖显式传 day 分支。对策：可选过滤条件恒绑定 1 参（day=None 时绑显式 NULL 让 COALESCE 回落默认值），无参路径必须有用例锁（tests/test_mineru_quota.py::test_no_arg_defaults_to_today）。通用教训：新增带占位符的查询时，params 语义先对齐 _exec（None≠no-op），参数分支全覆盖 |
| 26 | 纯章节标题页被判空白 → 章节锚全丢 → single_chapter 复核 | z-library 混合 PDF 常见「整页只有一个章标题」（如「爱的建构」「爱与艺术」「结\\n论」，5~7 字符）：文本层 `extract_pdf_text_pages(min_chars=20)` 把它排除在文本层外 → 进 OCR 队列 → 该文字层渲染全白（不可见文字层）→ `_is_blank_page` 通过 → 整页被空白吞（blank_skip/blank_inferred）→ 全书章节标题在正文里匹配 0 次 → 质检门命中率 0/8 → 降级 single_chapter → 标「需人工复核」（2026-08-27 实录 2 本：共产主义假设/爱的多重奏，历史 71 本 0 本）。**对策（2026-08-27 已修）**：`_classify_pdf_pages` 的 text_fallback 本就含所有短文本页（get_text 非空即入表，零额外成本）；`_ocr_worker` 两处 blank 分支（渲染 0.995 直接 skip / 重试穷尽 0.98 复判）落库前先查 text_fallback，`len(strip)≥2` 有字则用 `pdf_text_fallback` 兜底落库（同 OCR 失败链口径，confidence 0.5），保住章节锚；真白页（text_fallback 无此页）照旧 blank（坑点 13 判定不变，tests/test_recognize_logic.py::BlankRescueTests 双用例锁：rescue 与真白各一） |
| 27 | 09-05 排查误判三连：无日期日志 + MinerU 成功静默 + 读超时内部重试占槽 | batch_ocr.log 纯时分秒跨月追加，08-27 旧事故日志被当成「今天刚发生」，MinerU 被误判不可用（实际当天 3 次调用全成功、救援 234 页）——**根因一是日志无日期**：`setup_logging` datefmt 改 `%Y-%m-%d %H:%M:%S`（core/utils.py）。**根因二是 MinerU 成功时只写 db 不写文件日志**：`_document_ocr_pages` 成功分支补 `logger.info`（与 db.add_log 同文案）。**GLM 雪崩放大器**：读超时 60s 会触发 urllib3 Retry(total=3) 内部重试，一次调用挂 3×60s 占死 max_concurrent=2 的槽位、放大 429 雪崩——`build_retry_session` 改 `read=0`（读超时不内部重试，上层页级重试接管；core/generation/providers.py）。同批：`get_pdf_page_count` 0 页抛 FileDataError（防线③，09-04 半截 PDF 事故收尾，防线①由主 try except 标 error 天然覆盖）+ `assemble_blocks/_slice_md` 空页列表抛带语义 ValueError（防线②，tests/test_pdf_utils.py + tests/generation/test_assemble.py 锁）；`fallback_order` 短键名（glm/mineru/hunyuan/rapid）归一化注册键（绝根「Fallback 引擎 mineru 未配置」误导日志）。**遗留口径待拍板**：少数页真失败（非空白，页级 0.98 终判不接）→ 整本标 error（09-05 针灸学 372 页仅 1 页失败整本 error）；如需「高成功率标 partial/done+审计」是交付语义变更，须用户决策 |

| 28 | UI 图标三坑（Tk 尺寸 / 页签构建顺序 / 行尾） | ① **Tk 的 `-width` 带 `image` 时按像素解释**（不是字符）：图标按钮再传 `width=12` 会被压成一竖条——`_btn`/`_plain_btn` 一旦套上图标即丢弃 width 交内容自适应（改按钮尺寸时先确认有没有图标）；② **`_add_tab` 必须先 `setattr(self, "tab_main", frame)` 再调 `_build_main_tab()`**——builder 从 `self.tab_*` 取容器，先建后挂会 AttributeError: 'BatchOCRGUI' object has no attribute 'tab_main'（启动即崩，界面不出现）；③ **行尾**：`replace_in_file` 写出 LF 而仓库是 CRLF（core.autocrlf=true），多轮编辑后整文件行尾漂移（`git diff --stat` 会异常放大到几千行、`warning: LF will be replaced by CRLF`）；改完用 `\r\n` 重写回 CRLF 再提交（本批已回正）。图标本身：字形取自系统字体（Win11 `SegoeIcons.ttf` / Win10 `segmdl2.ttf`，码位两代兼容）+ 8× 超采样 LANCZOS 降采样；新增图标先在 `NAMES` 登记码位，**用渲染校验表人工核对语义**（码位靠猜易错，PIL `anchor="mm"` 渲染成图看确实长什么样），字体缺失时全 GUI 自动退回纯文字（`available()` 为 False），不崩 |

| 30 | EPUB 整章降级为纯文本（09-18 根因排查） | 现象：日志 `EPUB 章节 XHTML 校验失败，降级为纯文本` 反复出现，表格/加粗/列表在**整章**丢失（内容不丢，格式丢）。根因两层：① **清洗漏项**——OCR 输出的未闭合 `<sub>`（如 `K<sub>n}$elimination`）与裸尖括号噪声（`<d>` `<sein>` `<Nichtgruendenköennen>`，含非 ASCII 标签名）不在 R4 标签清单里，被 markdown 透传 → ET 校验 `mismatched tag`；② **渲染策略过粗暴**——`_chapter_to_xhtml` 一遇校验失败就整章转义降级，单个标签问题毁掉整章格式。对策：R4 补 `sub\|sup\|u\|s\|small\|big\|mark\|del\|ins`；新增 **R12**（剥掉白名单外的裸尖括号，`</?([^\s<>/]{1,40})>`）/ **R13**（删孤立空标题行——它是 EPUB 空 `<h1></h1>` 的来源，还会把一句话劈成两段，中医各家学说 chapter-231 实测）；`_chapter_to_xhtml` 校验失败后先走 `_salvage_balanced`（HTMLParser 重建标签平衡）抢救，救不回才真降级。R12 用「转义」而非「删除」（`<patrick abercrombie>` `<january 2003>` 这类带空格的同样要处理，删了会丢字）；抢救器另补三点：void 元素必须自闭合（`<br>`→`<br/>`，否则 mismatched tag）、无值属性补 `name="name"`（`<january 2003>` 在 XML 非法）、非法标签名/属性名丢弃（`<s®j5...>`）；`_md_to_xhtml5` 对 RecursionError（markdown 深层列表爆栈，马尔库塞文集书签章）临时抬递归上限重试。**实测全量 244 本 48637 分片：降级 0（抢救 10 处）**（tests/test_epub_generator.py::CleanTests 五项锁） |
| 31 | **PaddleOCR worker 中文全变替换符（09-30 修）** | 现象：`PaddleOCR classic worker` 出的文本几乎全是 U+FFFD（本地实测 **777/1029 字符**），质量门 `replacement_char` 会把每一页判乱码拒掉→该层形同废弃。根因：worker 经 stdout 走 JSON 行且 `ensure_ascii=False`（**原始中文**），父进程按 `encoding="utf-8"` 解码；子进程未设 `PYTHONUTF8`/`PYTHONIOENCODING` 时 stdout 用系统 locale = **GBK**，中文被写成 GBK 字节 → 父进程解不出 → 全替换符。**属隐式环境依赖**：只在 `PYTHONUTF8=1` 的 shell 里正常，换成无该变量的环境（计划任务 / 打包 exe / 干净 shell）即全废。修法：`paddleocr_adapter._start_worker` 显式 `env["PYTHONUTF8"]="1"` + `env["PYTHONIOENCODING"]="utf-8"`。判据脚本 `vendor/scripts/cmp_paddle_enc.py`（新旧解释器对比行为完全一致，证明与换解释器无关） |
| 32 | **Key 移出卡片后 GUI 盲区（09-30）** | 把 `model_cards.json` 里的 Key 挪进 `.env`（改用 `api_key_env`）后界面会出现三类误判，且都只在「卡片里没有 Key」时才暴露：① **GUI 是独立进程、从不加载 `.env`**——`load_env()` 原先只在 `main.py` 导入时执行，而 GUI 是拿 `subprocess` 跑 `main.py`，自己 `os.getenv` 恒为空；② **结构层列表按 `l.get("api_key")` 判有无** → 显示「⚠️无 Key」、编辑框空白 → 用户以为 Key 丢了而**重抄回卡片**（正是要避免的）；③ **`_test_struct_layer` 直读 `layer["api_key"]`** → 「测试」按钮必然失败。对策：`gui.py` 顶层补 `load_env()`；新增 `_struct_env_value`（`os.environ` 优先 + `_env_value` 文件直读兜底，不依赖加载时序）/ `_struct_layer_key` / `_struct_key_source`，口径与 `load_struct_layers` 一致（卡片 > `api_key_env` > 全局 `STRUCT_LLM_API_KEY`）；层卡片显示「Key 来自 .env(变量名)」、编辑框提示「留空即继续使用，无需重填」、留空时保持走 .env 不写回卡片。**注意 `_sync_env_file` 对空值跳过且不认识的键原样保留，所以卡片 Key 置空不会反向清空 `.env`** | ① **GUI 结构层「测试」按钮误报**：原 `max_tokens=8` 且不透传 `reasoning_effort`，推理模型把 8 token 全烧在 `reasoning_content` → 正文恒空 → 按钮报「失败」，用户误判成「连接不上」（实测 L1/L2/L3 端点全部 HTTP 200，网络无问题）；现按层配置透传 effort、额度提到 256，「正文空但 reasoning 非空」时明确提示「模型在思考、需关思考」而非笼统连接失败（gui.py `_test_struct_layer`）。② **`reasoning_effort:"none"` 不是所有端点都收**：`tokenrhythm.studio`（纪元律动/DeepSeek）只接受 `low/medium/high/xhigh/max`，传 `none` 直接 400 `UNSUPPORTED_FIELD`——坑点 7「推理模型必须 none」仅适用于接受该枚举的端点（GLM/SenseNova），不支持者**留空靠 `max_tokens` 兜**（正式调用 8192 够思考+出 JSON）。③ **hunyuan `_encode_image` 漏 numpy 分支**：只认 PIL/bytes/路径，而 fallback 链与 `ocr_fallback_only` 救援传的是 fitz 渲染 / `preprocess_image` 产物（ndarray）→ `open(ndarray)` 抛 TypeError → `invalid_image`，该层每次被静默跳过、白跑一趟才落 paddle（日志 6 次）；已补 ndarray 分支，口径对齐 `glm._image_to_base64` / `paddle._save_image`（tests/test_hunyuan_engine.py::EncodeImageTypeTests 锁）|

| 33 | **崩溃后状态不收敛 + 记账连坐（10-10 全链路排查）** | ① **processing 永不收敛**：文件状态机只往 done/error 推，全项目**没有任何一处把 processing 推回去**——进程被强杀/崩溃后那本书永远停在 processing，GUI 任务清单只认 done/error（永远显示「剩余」）、缓存面板只认 done（完全看不见），用户只能重新导入路径重跑（实测库中 10 本卡住，含 253MB 那本）。`usage_runs` 同理：`finish_run` 只在正常返回后调用，被 kill 就永远 running（25 条）。对策：`Database.reconcile_stale_processing()` 在批次启动时收口陈旧记录（GUI 走同一个 main.py 子进程，一次覆盖两条入口）。★**时间比较必须走 SQLite `datetime()`**：两列格式不一致（isoformat 的 `T` 分隔 vs 空格分隔），字符串直接比会因 `" "`<`"T"` 把**当天**记录全判成陈旧——正在跑的批次被立刻标 interrupted（我第一版就踩了，测试当场抓到）。② **记账写库失败连坐识别结果**：`_flush_ocr_usage` 无 try/except，且调用点在 `run_recognize` 的 try/except **之外**——一次 WAL 锁超时（`busy_timeout=5000` 抛 OperationalError）就让异常穿出去 → 文件标 error、输出环节不跑 → 几百页识别白干。对策：记账改旁路，失败只记日志。③ **`processed_pages` 重复计数**：救援链里 MinerU 补漏/主引擎重试/paddle→rapid 最后救援各对同一页再 `increment_processed` 一次，而它是裸 `+1` 不去重（实测 97 本 `processed_pages > total_pages`，最离谱 691/592）。续跑选页走 `get_done_pages` 不受影响，但 GUI 缓存面板直接显示这个数，任何按它判断「够不够」的新逻辑都会漏页。对策：识别收尾 `_sync_processed_pages` 按实际 done 页数收口。tests/test_stale_state_reconcile.py 锁 |

| 34 | **老库缺列 = 连打开都打不开（10-10）** | `CREATE INDEX ... ON usage_calls(run_id)` 写在 `_create_tables` 的 executescript 里，而 `CREATE TABLE IF NOT EXISTS` 对已存在的表**不补列**——老输出目录下的库只要缺 `run_id`，建索引当场抛 `no such column` → `Database()` 初始化失败 → **迁移根本没机会跑**，页级重试的 `UPDATE pages SET retry_count` 同样会炸。对策：① `_migrate_tables` 补列覆盖 `pages.retry_count` 与 `usage_calls/usage_runs` 的记账列；② 索引从 executescript 挪到 `_create_optional_indexes()`，**迁移之后**按「列确实存在」建。另：**残留 `.skip_signal` 会让下一批第一本书被静默跳过**——信号文件只判存在、不看新鲜度，上个进程若死在「写信号」与「读信号」之间（强杀/托盘退出走 `os._exit` 不清理）文件就留在原地；现批次启动前无条件 `_clear_skip_signal()` 一次 |

| 35 | **半成品能出书 / 续跑悄悄扣额度 / 一格式失败连坐全格式（10-10）** | ① **一个格式失败连坐全部格式**（`core/output_identity.py` `OutputTarget.generate`）：原先「所选格式缺任一个就 raise」，staging 临时目录随异常一起删除——md/txt 明明已经算好，EPUB 依赖一缺就**一本识别完美的书交付 0 个文件**。现逐格式独立取内容、独立落盘、独立记账，失败的进 `failed_formats`，`run_output` 把失败格式写进日志/复核原因后**照常交付其余格式**；全部格式都没产出才判失败（tests/test_output_identity.py）。② **续跑仍整本重解析、照扣 1 份额度**：文档级引擎上传的是整本 PDF，`pnums` 只决定哪些页落库，所以「19/112 续跑」= 再传一次整本、再扣 1 份——不说清楚用户会以为很便宜。现 `_document_ocr_pages` 在 `processed_pages>0` 时明确记一条续跑日志（仍整本上传、按文件计费、已完成页不重复落库）。③ **缓存重输出能把半成品书当成品**：`gui._reoutput_one` 用 `get_all_pages`（含 pending/error 页）且不检查文件整体状态，93 页没识别的书照样「重输出成功」并标 `output=done`。现开跑前统计未识别页，>0 直接拦下并说明「请先重跑识别」——与硬交付线第④条「识别完整才算 pass」同口径（tests/test_reoutput_guard.py）|

| 36 | **MinerU 升主引擎后的「旧角色残留」（10-10 配置核查）** | MinerU 当初按「失败页的兜底引擎」设计，2026-10-08 升为主引擎后一批设定对不上：① **额度只显示不参与决策**——每本书都扣 1 份起（超 200MB 切块还要多扣），一个 50 本批次最坏能吃掉 50+ 份，而原先只在批次开始 print 一个数字，注释却写着它是「整本切不切 MinerU 的决策依据」（代码里没有任何分支读它）。现按「批次规模 vs 剩余额度」做预警，额度不够就明说会有几本降级本地链。② **`ocr.circuit_breaker.*` 三键对当前主引擎全程无效**——它们控制 router 的**逐页主引擎**熔断器，而文档级引擎声明 `per_page_supported=False`，逐页路径根本不进熔断状态机；MinerU 真实的止损是适配器自己的 `_cooldown_until`，原先 30s 写死。现 MinerU 有自己的 `transient_cooldown_seconds` 配口，config 注释已标注各自适用范围。③ **`document_fallback_wait_seconds` 同为死键**（MinerU 当主引擎时 `document_fallback=None`）。④ **卡片缺主引擎最该调的参数**：`mineru-ocr` 卡原来只有 qpm/max_concurrent，`chunk_pages`（直接决定扣几份额度）与 `task_timeout`（大书会不会被误杀）只能改代码默认值——已补进卡片 extra。⑤ **GUI 并发默认值失真**：按 `is_local` 判定，MinerU 卡没该字段→当成网络引擎给 `ocr_workers=2`，而 main 会因 `requires_single_worker` 强制压回 1，用户看到一个永不生效的数字。现按文档级卡片置 1 且 `max_inflight=0`。⑥ **文档层全面过期**：架构图仍画着已退役的 GLM 活节点、MinerU 标着被实测推翻的「1000 页/天」；README 教的 `--ocr-card mineru` 会被**静默迁移成 PaddleOCR**（真卡片 id 是 `mineru-ocr`）——已按新角色重写。★`docs/batch_ocr-architecture.html` 是 architecture.json 的预渲染产物（8-27 生成），尚未重新生成 |

## 硬交付线（T5）

四绿 = pass：① epubcheck 0错0警 ② 守恒 ≥95% ③ structure_mode 有依据 ④ 识别完整（report.recognition 的 pending/error 均为 0——正文含「⚠️ 识别失败」块的不算成品；缺 recognition 键按 0 处理兼容裸报告）。任一不达标 = review（前端日志标红 + 需复核原因）。回归通过线（108 本）：epubcheck ≥106、结构 ≥104、守恒 ≥106、交付 ≥100。

配套防线（假成品）：v2 无章可交（全页空白/被排除，report.chapters 空）时 render 只剩书名标题行——run_output 与 GUI「从缓存重输出」都拒写空壳并标 output error，不落 done。

## 回归（scripts/regress_v2.py）

`python scripts/regress_v2.py`（全量 ~14min；`--sample N` 快速验证；`--skip-baseline`）。输出 `output/regression/{epub,reports,cache,summary.json}`。第 6 轮（2026-08-17）全达线：epubcheck 108/108、结构 104/108、守恒 108/108、交付 107/108、缓存确定性/no_chapters 防漏/无 LLM 基线全绿。4 本结构不可用均为物理极限（章头不在 OCR 文本，质检门拒绝幻觉锚点是正确行为）。

## 数据库约定

SQLite WAL + `threading.Lock()`，所有写操作走 `Database._exec`；改 schema 必须加 `_migrate_tables`。db 引擎字符串存 `glm`/`paddleocr`/`rapid`/`mineru`（非卡片 id）。

## 用户待办（提醒过）

**全部完成（2026-09-06 用户确认亲手走查通过，后续不再提醒）**：
- git 历史 GLM Key 清洗后不作废重发（2026-08-18 决定，未外传）。
- GUI 五项人工走查均已验证：F7 走查清单；托盘/通知（关窗收托盘、托盘菜单恢复/退出、批次完成气泡、收托盘后完成恢复窗口弹结算页）；单实例（重复点图标唤起不另开进程、托盘状态点图标恢复）；队列 UX（结算页「重新处理/一键重试未成功」、导入栏完成自动清空有失败保留、每行页级进度、停止/异常退出不弹结算页）；批次完成效果改版（「完成记录」重开结算页、主界面左右分栏、结算页 MinerU 剩余行）。
