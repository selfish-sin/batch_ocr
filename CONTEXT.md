# batch_ocr CONTEXT
> 当前状态（2026-12-29·云端补漏假重试与降级误报收口 + SoMark 1131 预算切片，M1，任务 `.trellis/tasks/archive/2026-12/12-29-cloud-fallback-false-alerts/`）：排查「很多失败」实为 14 本全 `done` 页完整，假失败感来自三处——①前置 SoMark 已试过后 router 仍逐页暂缓本地链，`_ocr_worker` 对 `not local_chain_failed` 空转 3 次 sleep 刷假 `retry_count`，现短路：尚有未试前置引擎则直断交 2.7 整批，否则直接 `ocr_fallback_only` 一次补齐；②SoMark `1131` 实为今日/月度免费剩余页数不够整块（免费 500/日+2000/月双上限，月度剩 37 页时不次日恢复），现 `SoMarkClient.usage()` 预切预算、1131 按复查预算 >0/=0/查询失败（300s）分流，切片页用 `quota_partial_skip`；③兜底引擎 `quota_error` 误发 `ocr_degraded` 触发桌面「主引擎需要你处理」，现 `_document_ocr_pages`/`_apply_document_pages` 增 `notify_degrade`（兜底三处传 False），纯空白/`quota_partial_skip` 打 INFO；另 Unisound `wait()` 失败文案不再截断拼原始 JSON（云端无原因写「云端未返回失败原因」）。验证 `scripts/verify.ps1` VERIFY OK（1532 passed + 1 skipped + 78 subtests）；不改 config 链顺序，未 push。
> 当前状态（2026-12-29·PaddleOCR-VL 1.6 → 1.8 模型升级，M1，任务 `.trellis/tasks/12-29-paddleocr-vl-1.8-upgrade/`）：官方异步 API（`POST https://paddleocr.aistudio-app.com/api/v2/ocr/jobs`，2026-12-03 文档更新）已把 `PaddleOCR-VL-1.8` 列为合法 `model`，请求/结果结构不变。卡片 `id` / `name` / `model_id`、`config.yaml` 的 `paddleocr_vl.model` 与 `lane_order`、`core/paddleocr_vl_cloud.py::DEFAULT_MODEL` 全升到 1.8；`core/engine_lanes.py::LEGACY_CARD_IDS` + `canonical_card_id()` 为旧 ID `paddleocr-vl-1.6` 的单一兼容别名，白名单/协议/Key/自动池去重/链别名/主引擎映射/GUI 探针与体检入口统一归一化。`useLayoutDeform` 默认关闭未启用；讯飞 `xoppaddleocrv16` 无 v18 对应 ID、本地经典 PaddleOCR 已下线，均未改。验证 `scripts/verify.ps1` VERIFY OK（1523 passed + 1 skipped + 78 subtests）、`scripts/health_report.py` 31 通过 / 0 警告 / 0 失败；未用真实 Token 做在线 1.8 解析探针，未 push。
> 当前状态（2026-12-26·MD → 精排 EPUB 全链路收口 + 增量同步 + main/GUI 接线，M1）：①上游清洗层 `core/text_utils.py` 前移 3 条幂等 OCR 垃圾清理（`$\underset{\cdot}$` / 孤立 `$\n$` / 过期签名云端临时图，保留 alt），`OUTPUT_RULES_VERSION` 9→10（`eb028c9`）；②下游 `scripts/build_epub.py` 经历 3 轮体检加固（`5230c89`/`eca7aef`/`9d17127`）：代码块保护、货币 `$` 防误杀、行内 `$$...$$` 降级、路径/中文引号伪公式剥 `$`、远程/缺失图剥离、标题上标脚注转 `<sup>`、书名页补 `dc:contributor`、宽表 `table-wrap` 横向滚动、暗黑模式 CSS、按 OPF `<spine>` 生成 `page-list`、中文 `toc-title: "目录"`、Pandoc 告警过滤与 `-j` 并行、EPUBCheck 并发安全临时目录、`--sync`/`--force` 增量目录同步与 `--cover` 封面嵌入；③`main.py --formats epub` 与 GUI 产出格式勾选「EPUB」（默认关）已接线为 MD 派生后置步骤（失败仅记 WARNING，不进三绿交付门与报告，不阻断 MD/TXT）。原归档 `.trellis/tasks/archive/2026-12/12-26-epub-pandoc-build/`。未 push。
> 当前状态（2026-12-25·阶段 2 云端基类统一 + 效率优化 + 引擎准入规范 + 存量清理，M2，任务已归档 `.trellis/tasks/archive/2026-12/12-25-stage2-cloud-base-cleanup-spec/`）：3 个 commit（`4194643`/`bdaaf55`/`1b66ec2`），要点：①新增 `.trellis/spec/backend/ocr-engine-onboarding.md` 权威规范（准入条件、九大强制规范、10 处注册清单与离线测试矩阵），并由 `index.md` 与 `AGENTS.md` 接线；②新建 `core/cloud_doc_base.py`（`BaseCloudDocumentEngine`/`PendingAbortTracker`/`make_cloud_session(trust_env=False)`/`_chunk_fits_upload` 单次导出），将 MinerU/Unisound/PaddleOCR-VL/SoMark/TeleOCR 五家文档级适配器统一迁入基类（修复分块失败切片 `chunks[idx:]` 漏页与 `TeleOCR.limiter` 缺失）；③`RapidOCREngine(lazy=True)` 懒加载并修并发初始化 `_initializing` 竞态、`main._filter_blank_pages_before_cloud`（≤30 页、保留坑点 26 短文本兜底）前置筛除空白页避免虚假二道云端降级、`auto_pool` 与 `lane_cards` 按待领书数精确建池；④存量安全清理：122 份泄漏 `output/logs/config.backup_*.yaml` 移入回收站（余 0），`xiaomi_server.log`（58.8MB）轮转为 `.1`，在线备份 `output/_custom/backup_stage2_cleanup_20261225/batch_ocr.db`（1379.7MB `quick_check=ok`）后将已完成书残留 143 条 `ocr_submissions.status='submitted'` 收口 `resolved`（余 `unknown` 1 条 `id=856` somark 无任务 ID）。验证：`scripts/verify.ps1` VERIFY OK（1464 passed + 1 skipped + 78 subtests）、`scripts/health_report.py` 32 通过 / 0 警告 / 0 失败、`DELETED_TRACKED` 空，未 push。
> 当前状态（2026-12-25·阶段 1 系统可靠性止血修复，M1，任务已归档 `.trellis/tasks/archive/2026-12/12-25-stage1-reliability-hardening/`）：5 个 commit（`976367a`/`7cbfb57`/`4550570`/`e0cdf87`/`92c0f2d`），要点：①`core/database.py` 改 `RLock` + `_query_one`/`_query_all`/`_exec_write` 把全部 30 处锁外 fetch 与游标关闭收进锁内，增 `resolve_done_file_submissions`；②`main._finalize_submission_records` 对已取回部分页且缺页仅 `empty` 的异步块收口 `resolved`、`run_recognize` 完结收口残留 `submitted`；③`assess_ocr_quality` 的 `repeated_char` 排除目录点引线误杀；④`evidence`/`llm_structure` 统一 `normalize_page_numbers` 堵 `toc_pages` 含 dict 崩溃；⑤`core/utils.atomic_write_text` 统一收敛 `.env`（带滚动 `.env.bak`）/`model_cards.json`/历史写入，`main._safe_print` 加锁吞 `OSError` 替换全部 98 处裸 `print()` 绝根 `[Errno 22]` 杀 lane；⑥`ocr_chains` 非默认路径备份落同级目录零污染 `output/logs/`、`xiaomi_server.log` 超 10MB 轮转、`gui.card_probe_plan` 补 `teleocr-parse` 零额度查询探针、`config.yaml`/`model_cards.json` 清零健康告警。验证：`scripts/verify.ps1` VERIFY OK（1446 passed + 1 skipped + 78 subtests，0 泄漏备份）、`scripts/health_report.py` 32 通过 / 0 警告 / 0 失败，未 push。
> 当前状态（2026-12-23·改动对抗式深查，任务已归档 `.trellis/tasks/archive/2026-12/12-23-adversarial-review-changes/`）：对 `4714f8d..e8f36a5` 做逐文件对抗复查并修复 7 个缺陷提交（`5aae44f` 看门狗跳过 `active_jobs` 防误杀长跑任务、`94d9b60` 429 改 `\b429\b` 词边界、`6098b2a` enabled 白名单 `xf`→`xf_ocr`、`d05fb16` `ThreadLocalSinkMixin` 懒初始化原子化 + 不可 weakref 引擎回退全局锁、`b2eb5ac` 清理已回收引擎锁槽、`a7b990c` `auto_card_ready` 合并卡片 `api_key_env`、`6852364` 复核 nit 收尾）；全量 1433 passed + 1 skipped（symlink 权限），未 push；复核 PASS 无 must-fix。取舍：看门狗只收口非活跃悬挂行（进程内死循环线程不再 DB 级收口，重启由新 generation sweep）；`\b429\b` 不命中中文紧邻的「429错误」；API 无 token / `testserver` Host / 输入根=项目根+temp 等前轮口径不变。
> 当前状态（2026-12-23·全项目审查漏洞分批修复，任务已归档 `.trellis/tasks/archive/2026-12/12-23-full-audit-remediation/`）：4 批 + 终审修复共 4 个 commit（5d5de79/b956644/0f1fce2/822cf7e），覆盖 P0-1～4、P1、P2；要点：PaddleOCR-VL 额度次日零点冷却、`ocr_fallback_only` 透传 image、`ocr_chains` 白名单补 `teleocr-parse`、`ThreadLocalSinkMixin` 线程隔离 sink + 异常兜底收口、`server.py` Host/参数/路径边界与任务看门狗、`single_instance` fail-closed 显式报错、`start.ps1` 去全局强杀。全量 1428 passed + 1 skipped（symlink 权限）；无明文 Key、无删跟踪文件。设计取舍：异常收口保留 `unknown` 防双倍计费；auto_dispatch 不重复追加无消费方 `stop_error_types`；API 默认输入根=项目根+系统临时目录，其它目录用 `BATCH_OCR_API_INPUT_ROOTS` 授权。
> 当前状态（2026-12-22·P0-5 PaddleOCR-VL 重试账本与历史备份清理，任务已归档 `.trellis/tasks/archive/2026-12/12-22-paddle-vl-retry-ledger/`）：`core/paddleocr_vl_cloud.py:_parse_one` 每次成功 `submit()` 独立分配 `ledger_key`（`#r{attempts}`）并把 `attempt_rec` 纳入 `records`，不再覆写同一行 `submission_id`；重提 N 次 = N 行账本、每行 `billing_units=1`，`_finalize_submission_records` 逐行收口、`_recover_cloud_submissions` 可按全部 job_id 取回（不改 schema / database.py / main.py）。定向 35 passed、相关回归 181 passed + 12 subtests。另按用户确认回收站清理 4 份历史 DB 备份（约 2.29 GB），B 级余 794 项 / 2816.3 MB。`.codebuddy/settings.json` 绝对路径 hook 已由 `4714f8d` 入库，无需改动。
> 当前状态（2026-12-22·深度清洁与架构漏洞审查，任务已归档 `.trellis/tasks/archive/2026-12/12-22-deep-cleanup-architecture-audit/`）：可恢复清理 81 个字节码缓存（2.58MB）；B 级 798 项/5.1GB 已分四类待用户定夺（`cleanup_scan.py` 按 `.log` 后缀判 A 有误删风险，41 个日志未动）；只读审查发现 PaddleOCR-VL 漏 `quota_error` 冷却、`ocr_fallback_only` 丢 `image` 绕过截断门、`ocr_chains` 白名单漏 `teleocr-parse`、`submission_sink` 实例属性跨书串 `file_id`、`start.ps1` 全局强杀 8000 端口等，均只出建议未改业务代码。
> 当前状态（2026-12-14·账本门禁与租约收口加固，任务已归档 `.trellis/tasks/archive/2026-12/12-14-ledger-lease-hardening/`）：复查上一任务的 4 项缺口已修——①TeleOCR 提交确定性失败（bad_request/auth_error/quota_error/missing_api_key 等）收口 `lost` 释放页预留，瞬时失败保留 `unknown`；②MinerU/SoMark/PaddleOCR-VL/Unisound 全部在 POST 前预留（`ledger_error` 阻止上传、同家未决页整块跳过 `submission_pending`），同步 SoMark 结果用 `final=True` 收口；③`server._run_job` 捕获 `_LeaseLost` 后按 generation fencing 写 `interrupted`，不再依赖后继 sweep；④心跳续租异常不杀线程、`_lease_ok` 校验 `expires_at > now`。账本同 key 续报复用原行（原地重试不被自己挡住）。定向 270+11 passed、`test_server_jobs` 连续 10 次稳定；`CONTEXT_PITFALLS.md` 坑点 104。
> 当前状态（2026-12-14·提交账本与 API 状态修复，任务已归档 `.trellis/tasks/archive/2026-12/12-14-submission-api-state/`）：云端 OCR 免费后首家 unknown/partial 允许后续已配置云端只接尚缺页，同 provider 未决页跨进程抑制重提；TeleOCR **POST 前**写 unknown 账本，轮询耗尽保留 unknown 不自动解锁；API job 状态落 `output/api_jobs/api_jobs.db`，重启遗留 pending/running→interrupted（不重跑），service lease generation fencing，可选 `Idempotency-Key` 同 key 同请求只跑一次，HTTP 错误补稳定 `error_type`。`Database` 连接改 `cached_statements=0`（跨线程共享时语句缓存会偶发旧快照）。定向 149 passed、API 测试连续 20 次稳定；全量验证见任务阶段记录。
> 当前状态（2026-12-13·TeleOCR 双账号 Key 池）：TeleOCR 从单 Key 改成双账号池（`.env:TELEOCR_API_KEYS` 逗号分隔，额度叠加约 10000 页），owner_key 绑定保证 Pull 轮询用提交账号的 Key，auth/quota 故障按实际 Key 切换、全池耗尽才冷却；保持 1 QPS 串行不提速；三处 Key 映射（engine_lanes/gui/health_report）池优先。全部 pytest 1375 passed。任务 `.trellis/tasks/12-13-teleocr-key-pool/`；真实端到端额度切换待实际跑量验证。
> 当前状态（2026-12-13·引入 TeleOCR-Parse 文档级云引擎）：新增 `core/teleocr_cloud.py`（天翼星辰 8000400022，`doc_async` Pull、1 QPS、页号 0 基映射、提交前按 ≤10MB 二次细分块、额度冷却到次日零点），卡片 `teleocr-parse` 手动可选、**不进默认自动池**；Key 只读 `.env:TELEOCR_API_KEY`。注册链：`extra_engines` 工厂 + `main._create_ocr_router` 双键 + `engine_lanes` 五处白名单。全量 pytest 1358 passed。任务 `.trellis/tasks/12-13-teleocr-provider/`；真实 Key + 小样本端到端未跑（待用户放 Key）。
> 当前状态（2026-12-10·删 EPUB + MD 体例重构）：EPUB 生成整体下线（外包给其他 agent 基于 MD 做精排版），`core/epub_generator.py`/`epub_validator.py`/`generation/cover.py` 删除，CLI/GUI/脚本/依赖/打包触点同步清理；删除安全性用「三本书重出 MD/TXT 逐字节一致」验证（阶段 A）。MD 定位改为「人类可读 + agent 可消费」的中间表示：文首 YAML front matter、稳定章节 ID `ch-NNN`、页锚点 `<!-- page:N -->`、`## 目录` 由结构化 chapters 直接生成（`<!-- toc:begin/end -->`，不再扫全文），清洗规则到 R16，交付门维持三绿。阶段 B 三本（教材/学术/扫描件）重出体例核对全过：front matter 合法、目录死链 0、页锚点单调、TXT 首行非 `---`。存量 583 本不重出。全量 pytest 1320 passed。任务 `.trellis/tasks/12-10-remove-epub-md-paradigm/`，体例契约见 `docs/md-generation-paradigm.md`。
> 当前状态（2026-12-09·云知声模型与限额口径修正）：卡片 `U2-OCR` 不再硬归一到 `u2-flash`——12-09 零额度探针证明 `u2-ocr` 建任务已开通（`100002 data not found` 只是探针 file_id 无效），而 `u2-flash` 撞 `403/100110 五小时上限` 且被 `_classify` 按 HTTP 403 误判 `auth_error` 永久判死、移出自动分发池。`normalize_model()` 收敛到官方 `u2-ocr`（显式模型保留）、`DEFAULT_MODEL=u2-ocr`、`100110→quota_error`（1800s 冷却）。日志/DB 实证：754 页书第一块 JSON 与 MD 均只有 78/100 页，`12–33` 整段云端未识别（两次提交一致），非本地页映射问题。1 页真实 PDF 用 u2-ocr 端到端 Success、JSON/MD 正文齐全。提交 `5ff00d1`。`config.yaml` 里用户手工移除的 `lane_order` 未动，是否恢复由用户决定。
> 当前状态（2026-12-08·全链路质量治理第一轮）：结构层加锚点分散度质检（坏缓存读取时复核，不升 `OUTLINE_RULES_VERSION`）、丛书总目页识别、小节规则提升并排除页眉/篇标题；清洗层支持嵌套 JSON 配平删除、PDF 附件页剔除、`\u` 转义不判 LaTeX、CIP 作者/译者提取与 `dc:contributor`；复核开关改单源 fail-closed、卡片原子写、报告过滤同串/非法 reason/重复；DB 清 222 页（78 幻觉 + 144 附件页）。《胡塞尔 第4卷》《温病学》重出通过（epubcheck 0 错 0 警），全量 pytest 1333 passed。C4 其余坏缓存书（44 本）重出与 C3 脚注推进中。
> 当前状态（2026-12-08·卡片接口协议统一）：把「这张卡怎么调」从 `gui._do_test_connection` 的 id 硬编码提成单一事实源 `core.engine_lanes.card_api_protocol()`（`orchestrator/local/doc_async/openai_chat/layout_parsing/unknown`，判不出返回 `unknown`、**不再兜底 layout_parsing**）。连接测试按协议分派：PaddleOCR-VL 改用 `GET /jobs/<假id>` 验鉴权（404+11001=通、401=Key 错），SoMark 改用 `POST /usage` 表单 `api_key`（200+code=0 带剩余页数），两者零解析额度；`auto-ocr` 只列池内各卡协议/适配器状态（顺带暴露 xf-ocr 是逐页引擎、启动时被静默丢弃）。判分卡：`core.ocr_judge.resolve_judge_mode()` 按模型能力决定 jev/generic（Hy4-flash 不支持 `minicpm_ocr_jev` 扩展，实测 generic 才拿到 prob_yes），`_set_card_model` 切换模型时同步写 `extra.mode` 并在卡片行显示协议。整页复核卡从已删除的 step-5 改回 TokenRhythm `mimo-v2.6-flash`（MiniMax 也 402）。体检新增「卡片协议自洽」组（协议可判定/有适配器/Key 可解析/决策卡 mode 自洽/不引用已删结构层）。全量 pytest 1298 passed。
> 历史状态条目（2026-12-07 之前）见 [docs/CONTEXT_STATUS_HISTORY.md](docs/CONTEXT_STATUS_HISTORY.md)。

## 一分钟速览

批量 PDF/图片 OCR → Markdown / TXT。正式流程：`recognize` + `output`。

```text
输入 -> scanner -> Database
              -> OCREngineRouter（主引擎 → 本地逐页链 xiaomi→rapid → 云端文档级 mineru）
              -> run_output -> core/generation/pipeline（六阶段）
              -> output/books/{markdown,txt}/{name}.{md,txt}
```

GUI 关窗收进系统托盘（后台继续），退出走托盘菜单「退出」（强杀全部子进程树）；桌面通知只发必须人工处理的事件（见坑点 18）。批处理干净完成后：导入栏自动清空（有失败/跳过则保留）、弹「批次完成」结算页（重新处理 / 一键重试未成功 / 打开输出目录，见坑点 21）；结算内容定格为 `settlement_snapshot` 快照，操作按钮行「完成记录」可随时重开（弹窗被关掉/挡住也不丢）；主界面「批次完成效果」区左=用户清单、右=批次完成结果（计数/交付判定/需复核明细/未成功/MinerU 剩余额度，实时刷新）；用户清单每行显示实时页级进度、头部计数按已完成/失败/跳过/剩余分开统计。窗口收托盘期间跑完的批次也会先恢复主窗口再弹结算页（2026-08-24 改，原收托盘不弹窗）。

## 引擎档位（v2 现状）

| 档位 | 引擎 | 默认 | 说明 |
|---|---|---|---|
| **编排层（默认）** | **自动分发（auto-ocr 卡）** | **是** | 不绑定具体引擎：按书依 `auto_dispatch.lane_order` 在云端引擎之间分派（默认 MinerU → PaddleOCR-VL → SoMark → 讯飞，GUI 可勾选/排序）；**云 OCR 免费后只把尚缺页交给下一家**，首家 unknown/partial/submission ID 不再挡切换，同家未决页由账本抑制；取消立刻停。逐页兜底仍走本地链。选它就不用逐本选模型；单本要指定引擎时在行级下拉覆盖 |
| 文档级兜底（唯一） | **MinerU 云（mineru-ocr 卡）** | 是（可当主引擎） | mineru.net v4 API，整 PDF 上传按页回填 md；**免费 5000 份文件/天（★按文件计费，不是按页）**；单文件 ≤200MB、≤200 页。pending 时会把整条流水线钉在同步阻塞上（实测两批 pending 12+ 分钟、进程消失），故有 300s 硬放弃。作主引擎时仍不自我兜底（`document_fallback=None`），失败页走本地链。**PaddleOCR 云（paddle-cloud）已于 2026-11-26 下线**：AI Studio 当日 43 个作业仅 4 成功、服务端随机 500，客户端一次失败丢整块 100 页 |
| 高·本地 | Xiaomi-OCR-0（xiaomi-ocr 卡） | 兜底首选 | llama.cpp Q8_0，**资产在项目内 `vendor/`**（`vendor/llamacpp/` + `vendor/models/xiaomi-ocr-0/`），免 Key；服务端 `--image-min-tokens 1024`；llama-server 跟随宿主进程退出（零孤儿），批次开始预热（`ocr.engines.xiaomi.preheat` 可关）；GUI 卡片显示服务真实状态 + 「拉起服务」按钮（**数据驱动：`_is_local_server_card` 按 `extra.local_server` 判定**）。实测冷 4.4s / 热 2.7s 每页、显存 +1.43GB、输出全角标点+原生圈码；**Real5 抗干扰榜 95.24 第 1**（TeleOCR 该项无数据）、OmniDocBench 96.83、Wild 87.94。**MinerU 额度打满后的第一道接住者** |
| 文档级云（手动 / 自动） | PaddleOCR-VL 1.8 / SoMark | 否 | 2026-12-01 新增，可手动选，也已加入自动分发池（GUI 可勾选/排序）。PaddleOCR-VL 12-29 升到 1.8（PP-DocLayoutV4；卡片 `paddleocr-vl-1.8`，旧 ID `paddleocr-vl-1.6` 经 `canonical_card_id` 兼容），25 页/块、随机 500 重试；SoMark ≤300 页/块、0 基页号映射、免费 500 页/日 + 2000 页/月双上限，`/usage` 预算预切与 1131 分流（坑点 94），并作 Xiaomi 前置替代。Key 分别读 `.env` 的 `PADDLE_AISTUDIO_TOKEN` / `SOMARK_API_KEY` |
| 文档级云（自建 / 可进自动池） | 云知声 U2-OCR 异步解析（`custom_<ts>` / `u2-ocr`） | 否（需勾选） | 2026-12-01 晚按 Base URL 自动识别为 `unisound`；权益名 U2-OCR 归一为官方文档 API 模型 `u2-ocr`（12-09 实测已开通；旧硬归一 `u2-flash` 有 5 小时上限且限额码 100110 曾被误判鉴权错误），`/v1` 尾段自动去掉，Key 读卡片 `api_key_env`。U Plan Free 赠送 U2-OCR 额度；12-09 已 1 页真实解析 Success（JSON/MD 正文齐全） |
| 低 | RapidOCR | 兜底 | 进程内 ONNX，快 |
| 退役 | 本地 PaddleOCR 经典 / 本地 MinerU / VLM-OCR / **HunyuanOCR-1.5** / **GLM-OCR** | — | **PaddleOCR 经典于 2026-12-01 下线**：卡片删除、`removed_builtins`、`fallback_order`/默认链 xiaomi→rapid、`engines.paddleocr.enabled:false`；源码保留（C 级禁删）。**GLM-OCR 于 2026-10-08 因额度耗尽彻底卸载**：适配器 + 卡片 + 全链接线已删（git 可回溯），router 的 `glm_engine` 参数与 `glm_error` 别名保留供历史记账行解读。**HunyuanOCR-1.5 于 2026-10-08 连权重一并删除**（`vendor/models/hunyuan-ocr-1.5/`，**实占 3.7GB**——含 GGUF 与完整 HF 原始权重/dflash 子模型，比先前记录的 1.25GB 大得多）；它 09-30 即被 Xiaomi-OCR-0 取代、全历史仅处理 1 页、Real5 90.32 显著低于小米 95.24，回滚价值已尽。适配器文件 `core/hunyuan_ocr_adapter.py` 与其测试保留 |

**兜底链 v4（2026-12-01 用户要求 SoMark 替代 Xiaomi 并排其前）**：`主引擎 → SoMark 前置文档替代 → 本地逐页链 → MinerU 后置 → error`。**2026-12-09 起四段链统一由 `core/ocr_chains.py` 的 `load_chain_config()` / `resolve_chains()` 解析**：`ChainConfig` 只存 config.yaml 里写了什么，`ResolvedChains` 才按主引擎与引擎实例算出四段链 + `inert`（配了但没生效，如 `xf-ocr` 写在 `lane_order` 却是逐页引擎）；GUI「模型配置 → 引擎链管理」与 CLI 共用同一出口，一次保存写回 config.yaml（写前备份：默认 `config.yaml` 写 `output/logs/config.backup_*`，非默认路径写同级目录）。`dispatch` 保留完整候选不按 `max_lanes` 截断（故障换家需要），真正 lane 池由 `auto_pool_cards()` 截断；`max_lanes=0` 是**单本串行**，不是关闭自动分发。

① **前置文档替代** `somark-ocr`（`ocr.engines.fallback_order` 第一项；文档级，不进 router 逐页链）。失败页在 router 内暂缓 xiaomi/rapid，返回 `early_document_fallback_needed=True` + `local_chain_failed=False`，由 `run_recognize` 先整批交 SoMark 救援；只传剩余未完成页。SoMark 已试过仍缺页时逐页 `_ocr_worker` 不再重试空转，直接 `ocr_fallback_only` 走本地链（坑点 94）。
② **本地逐页链** `xiaomi-ocr → rapid-ocr`（PaddleOCR 经典已下线）。SoMark 救不回的页才走这条链；`ocr_fallback_only()` 仍保留完整本地链供后置救援。
③ **后置云端文档级** `mineru`（`ocr.document_fallbacks`）。本地链仍救不回才轮到 MinerU，每档独立 try，救回即从集合剔除。
④ 三层都没救回 → 标 error（诚实口径，不静默）。主引擎本身是文档级时不重复挂整本云端链（避免双倍计费），失败页走 SoMark→本地链。

**选 auto-ocr（自动分发）时**：主引擎是编排层（`document_level=True`），它自己按 `lane_order` 顺序调云端引擎（默认四家，GUI 可改；`document_order` 仅旧配置兼容）、**只把尚缺页交给下一家**（`page_engines` 按页记真实引擎）；因此 `document_fallbacks` 恒为空。`main` 2.5/2.7 的前家跳过按 id + 实例双重去重，取消才停；云端没返回的页照旧走本地 `xiaomi→rapid`。

**错误语义统一（三层，别混）**：
- **页面属性**：`sensitive_content`（内容审核拦截，含讯飞 400 的 code 10040/10014）、`low_quality`（复读/乱码）、`empty_result` → **不计引擎熔断、不重试**，直接换下一个引擎。
- **瞬时故障**：`network_error`/`server_error`/`rate_limited`/`timeout`/`endpoint_error` → 计冷却/熔断，保留逐页重试预算。
- **永久错误**：`missing_api_key`/`auth_error`/`quota_error` → 逐页引擎立即断出交兜底；文档级引擎走自身冷却（quota 锁到次日零点）。

**质量门**：任意引擎返回文本但明显乱码（替换符/控制符/单字符占比>60%/冷僻符号>15%，`assess_ocr_quality`）→ 视同单页失败，主/兜底各层全引擎生效；「整页复读同一句话」也归这道门（`is_repetition_loop`，坑点 44）；带图截断检测按 `OCREngineRouter._TRUNCATION_GATE_ENGINES`（`{glm, xiaomi, hunyuan}`）判定，paddle/rapid 有词级 confidence 故不做。

**主引擎不健康**（available=False 或熔断）→ **轮询等恢复**（每 2s 查 `primary_ok`，恢复即提前继续；上限 `ocr.document_fallback_wait_seconds` 默认 120s）→ 仍不可用才整本切云端，且只对**文档级主引擎**生效。熔断参数 `ocr.circuit_breaker`：默认 5 次 / 30s 起步，反复熔断冷却翻倍 30→60→120…封顶 300s，成功归零。

## 云端文档级引擎策略（MinerU，2026-11-26）

**止损铁律（2026-11-25 事故后固化，已进代码不再只写文档）**：
- **pending 硬放弃**：`mineru.pending_abort_seconds` 默认 300s。连续拿不到 running/首页进度就直接抛 `timeout` 交下一档——排队不会因多等而变快。旧行为是干等满 `task_timeout`（1200s），实测两批 pending 12+ 分钟后进程直接消失。
- **只接本地链的漏**：文档级引擎不再接"主引擎一失败"的页，只有本地 `xiaomi→rapid` 全败才轮到云端。
- **账号级串行（2026-11-26）**：`core/account_gate.py` 按「引擎+账号」建进程级信号量，容量 = 界面「同时上传」（`--cloud-inflight`，默认 2；1 = 严格一收一出）。一个任务「上传→等结果→下载落盘」全程占位；所有书/所有块/所有线程共用同一把闸。MinerU、讯飞、PaddleOCR-VL、SoMark 等云卡都已接入——这才是「会不会同时传多个文件」的唯一决定项（详见坑点 77）。
- **云书级并行（2026-12-01 晚；2026-12-09 单一出口）**：`ocr.engines.auto_dispatch.lane_order` 的顺序与成员由 GUI「引擎链管理」维护，**以当前 `config.yaml` 为唯一事实源**（不在文档写死默认池，避免随卡片调整漂移；`document_order` 仅旧配置兼容；ModelBest 0 页、DeepSeek 复读，均已退出自动池且不再补回）；**池构建是「探测 max_lanes+1 个候选、补满 max_lanes 家即停」**；选 auto-ocr 且池内 ≥2 家时走 `main.run_auto_lanes`，每条 lane 一次一本、跑完一本领下一本（`AutoBookQueue`），>300 页的书**优先**给文档级云、只剩大书时逐页 lane 兜底领。界面「同时跑几本书」= lane 条数（`--auto-lanes`），「同时上传」= 每家云在飞任务数。
- **MinerU 补漏只吃漏页额度**：fitz `doc.select` 只把漏页抽成临时 PDF 上传，漏 5 页花 5 页额度。
- **任务归属 key（2026-12-01 事故）**：KEY 池可能是多账号混编，batch 属于创建它的账号。轮询必须钉住提交 key（`_poll_batch(owner_key=...)`），归属 key 出 key 级错误只判死它、不换 key 继续查；响应 `code=-60012` 是「任务不属于本 key」，按 `task_not_found` 立即失败，别当 `state=unknown` 干等；**空 body 的 403 按 `rate_limited` 处理**（MinerU 鉴权/额度错误会带 JSON），不能判死 key。恢复取回先 `_resolve_batch_key` 探测归属 key。详见坑点 92。

```text
一本书 → 检出需 OCR 的页（PDF 文本层页跳过，不浪费额度）
     → 按 190 页/份切块（API 单文件 ≤200 页上限，留余量）
     → 每块 = 1 次任务提交 = 扣 1 份额度（★按文件计费，与该块页数无关）
     → MinerU 返回每页 md，成功页直接落库
     → 失败页留在 pnums → SoMark 前置救援 → 逐页链 xiaomi-ocr → rapid-ocr → MinerU 后置
```

- **官方限流策略（2026-11-24 记录自 mineru.net 接口页）**：
  - 提交任务接口（单文件创建解析任务 / 文件批量上传解析 / urls 批量上传解析**共用一个频控**）：**50 个文件/分钟**。
  - 单个用户一天最多上传 **5000 个文件**，其中 **html 文件最多 100 个**。
  - 获取任务结果（单任务 / 批量结果**共用一个频控**）：**1000 次/分钟**。
  - 官方保留「根据系统负载动态调整限流策略」的权利；**超出限制的请求将被系统拒绝**。
  - 对照本项目实际用量：workers=1 一本一本处理，每本按 190 页/份切块，**账号闸门默认容量 2（`config.yaml:22 max_inflight`，2026-11-26 用户确认；1 = 严格一收一出）** → 提交峰值**远低于 50 份/分钟**（442 本批次全天只提交 41 份）；轮询侧 _poll_batch 2s→10s 退避、单账号同时 1 个任务 → **远低于 1000 次/分钟**；本项目只喂 PDF/图片，**不涉 html**，不受 100 个/天约束。客户端自查日额度在 config.yaml 的 ocr.engines.mineru.daily_file_cap（5000，按提交份数计）。
  - ★**2026-11-24 全线 pending 事故**：旧 MINERU_API_KEY 下所有任务「上传成功但 state 恒为 pending」，每本白等 1200s 任务级超时；换新 key 后同一 1 页探针 **10 秒内 done** → **是 key/账号层面的问题，不是服务端故障**。排查这类「全线 pending」先换 key 验，别先判服务端（判定手法：POST file-urls/batch → PUT 预签名链接 → GET extract-results/batch/{batch_id} 看 state：pending=队列不动、done=出结果、failed=任务级失败）。
- **额度成本**：8 页书 = 1 份；191 页 = 2 份；400 页 = 3 份；1000 页 = 6 份。
- **额度耗尽熔断**（10-08 修复）：`quota_error` 原先既不置 `_fatal_error` 也不冷却 → `available` 恒 True，**当天打满后每本书仍会白跑一次上传往返**（含 3 次重试 + 2/4/6s 退避）。现改为**长冷却到次日零点**：当天剩余书籍直接走本地链，次日 0 点自动恢复云端。
  - 不能用永久熔断：额度按自然日重置，永久停摆会让次日也不干活（与 `auth_error` 的区别）。
- **错误类型传递链**（同批修复）：`parse_pdf` 把块级异常写进 `errors` 时曾用 `unknown` 兜底非 `MinerUApiError`，且适配器用 `split(":")[0]` 取类型——而真实消息常含冒号（「上传失败 HTTP 429: rate limited」）会切出垃圾值，两者叠加导致 `quota_error` 永远到不了 `_mark_failure`。现改为：API 层保留真实 `error_type` 前缀（非 API 异常标 `internal_error`），适配器用 `split(":", 1)[0]` + `_KNOWN_ERROR_TYPES` 白名单校验后取用。
- **`config ocr.engines.mineru.fallback` 决定 MinerU 是否进文档级兜底链**：`true` 且 MinerU 非主引擎 → 挂进 `document_fallbacks`；MinerU 自己作主引擎时仍不自我兜底（`_doc_chain` 整条为空，失败页走本地链）。2026-11-26 起云端文档级只剩它一家，这条链实际只有一档。
- **单文件 200MB 上限按体积自适应切块**（10-10 修复）：原先只按**页数**切（190 页/块），**不看体积**——云端对超限文件是硬拒（`task_failed: file size exceeds limit (200MB)`），白跑一次上传往返不说，整本直接判死。实测 253.8MB/112 页的高清扫描书整本 0 成功。现 `MinerUClient._extract_chunk` 在**上传前**量导出体积（`MAX_FILE_BYTES=200MB`），超了就**按页二分重切**（必要时递归到单页）；单页仍超限则明确报 `bad_request` 交逐页本地链兜底。同书实测：整块 253.8MB → 自动切成 123.7MB + 130.1MB 两块，112 页全覆盖、页码映射不错位。**别再把它当「按页数够了」的事**——扫描件页均体积方差极大，只能按体积切。
- **文档级引擎不得进逐页调用路径**（10-10 修复）：MinerU 的 `ocr_image` 只是占位（恒返回 `internal_error`「不走逐页 OCR」）。原先 router `ocr_image` 照调不误 → 文档级整本失败后，逐页循环每页一次**假失败** → 连续 5 次推爆熔断 → 30s→60s 冷却空转，整本几百页卡在「跳过主引擎/半开试探」里打转（日志刷屏 `from=mineru to=xiaomi error_type=circuit_breaker`）。现由引擎显式声明 `per_page_supported=False`（MinerUCloudEngine 已加），router 逐页路径据此直接跳过主引擎、**且不计入熔断**（结构上没这接口 ≠ 引擎故障），错误类型记 `document_level_only`。**不靠 `document_level` 推断**：文档级 ≠ 不能逐页（测试替身即反例），所以是独立标志位。
- **同账号上传窗口（2026-11-26，`core/engine_lanes.py` + `core/account_gate.py`）**：账号闸门容量默认 1 → 同一账号同一时刻**只有一个文档块在飞**（提交→轮询→下载全程）；`DocumentWindow` 负责「一本书没跑完不放行下一本」与块级窗口，块并发被在飞上限封顶。`quota/auth/missing_api_key/timeout` 命中后**本书剩余块不再提交**，剩余页统一记该错误类型，避免逐块撞同一账号问题；已提交块不打断。**出书（run_output）走 `OutputPool(1)` 与识别 lane 解耦**——书 A 出书未完成时书 B 已开始上传；放行只看「本书块全部返回并落库」，不等本地出书。
- **书级暂停（2026-11-26）**：GUI「暂停」写项目根 `.pause_signal`；main 在**书边界**（每本书开始前）轮询，当前书剩余块继续跑完、暂停期间零新提交、继续后不重传已完成块。开跑前无条件清陈旧信号（与 `.skip_signal` 同口径）；`[STATUS] stage=暂停中/暂停/继续` 三态，GUI 暂停期间不得判卡死。粒度只有 `book`（`--pause-granularity book`）。
- **按书选模型（2026-11-26）**：`--file-engines <manifest.json>`（`{"version":1,"default":"xf-ocr","files":{"<绝对/相对路径>":"mineru-ocr"}}`，相对路径按 manifest 目录解析）；优先级 manifest > `files.ocr_card`（续跑沿用用户上次选择）> 批默认（`--primary/--ocr-card/slots.ocr`）。未知卡片或非法 JSON → 退出码 2，不处理任何文件。多卡时 `run_workflow_lanes` 每卡一条 lane：文档级 lane 恒 1 本书、逐页 lane 用 `--workers`；本地引擎（xiaomi/paddleocr/文档级客户端）全进程共享，**Rapid 不共享**（按 lane/worker 线程克隆）。**GUI 提交窗口**：清单上方「每批提交」可选 2 本 / 4 本 / 全部（默认 4）——只把前 N 本交给子进程并锁定对应行，其余行留在清单里可继续选模型/加书；每批跑完 `_finish` 用同一 batch_id 自动续跑剩余 pending（行级选择按路径存 `_card_by_path`，重建清单/续跑不丢）。GUI 行级下拉首项显示「跟随本批 · <本批模型>」，改本批模型时实时刷新（消除「上面写 A、下面写跟随默认」的二义）。
- **二分重切：一侧坏掉不能连坐另一侧**（10-10 修复）：`{**f(chunk[:mid]), **f(chunk[mid:])}` 这种写法在左边抛异常时**右边根本不执行**——一个超限单页就能让右半完全合规的页一次云端解析都没跑，整本书退回慢速逐页链。现两侧各自 try，成功的页并入 `ChunkPartialError.pages`（嵌套重切时逐级上抛并合并内层部分结果），`_merge` 只给「真的没拿到结果的页」记 error。
- **错误类型白名单必须与 `classify_llm_error` 对齐**（10-10 修复）：白名单漏了 `network_error`/`endpoint_error`/`sensitive_content`/`unknown_mineru_error`，这些会被改写成 `unknown` → `_mark_failure` 命中不了任何分支 → **网络故障零冷却，每本书都白跑一次完整上传往返才失败**。另给 `_mark_failure` 补 else 兜底告警，`cancelled`（用户中断）明确不冷却不永久停摆。
- **部分成功也必须止损**（10-10 修复）：多块书里块 1 成功、块 2 报 `quota_error`/`auth_error` 时，`ok=True` 走成功分支**根本不调 `_mark_failure`**——额度打满/Key 失效要等到「整本全灭」才被发现，当天剩下的书本本白跑上传往返。现 `_stop_types_in(errors)` 扫全量 errors，命中就熔断。
- **轮询超时不重试**（10-10 修复）：`timeout` 原先不在永久错误白名单里 → 3 次重试把单块最坏耗时放大到约 60 分钟且期间零进度输出。已等满 `task_timeout`（默认 1200s）再重试不划算，直接放弃该块退逐页链。
- **文档级长阻塞要接「跳过/停止」探针**（10-10 修复）：`ocr_document` 是一次无返回的长调用，逐页循环里的 `_skip_requested()` 够不着，用户点跳过时 GUI 看着像卡死。现 `MinerUClient(cancel_check=...)`（main 传 `_skip_requested`）在轮询循环里检查，命中抛 `MinerUCancelled`。
- **页码越界要报错，不能静默错位**（10-10 修复）：`page_idx` 解析不出来时原 `or 0` 会把全书块塌到第 0 页 → 「第 1 页 = 整本书正文、其余页空串」，每页都有内容、质量门还过得去，**静默产出一本错位的书**。现 `_parse_zip` 在「全部块都没有可解析 page_idx」时抛 `invalid_response`；`_extract_chunk` 校验返回页码是否越界（1 基/块外页会导致整体错位一页）也抛错。宁可整块退回逐页链，也不能交一本内容错位的书。
- **多块并行用 `as_completed` 而非 `pool.map`**（10-10 修复）：`map` 按输入顺序产出，快块结果要等最慢块结束才并进来——多块并行省时间的效果被慢块吃掉，表现上就是「整本卡住没动静」。
- **上传要按「传输时长」设计，不是按固定超时**（10-10 第二批修复，坑点 39）：体积自适应超时（下限 120s / 上限 1800s，按 ≥128KB/s 估 + 1.5 倍余量）、文件对象流式发送（不再 `f.read()` 整个进内存）、写超时交外层换新链接重试、**体积 >80MB 的块失败即二分重切**；成功日志记实测 MB/s——下次一眼定性是链路慢还是云端不收。
- **降级必须可见、额度必须贴消费处落账**（10-10 第二批修复，坑点 40）：`[EVENT] ocr_degraded`（带 `permanent`，GUI 分流「需要你处理」/单本降级提醒；**只报主引擎永久错误与整本 0 成功**，兜底引擎传 `notify_degrade=False` 不报，掉几页但其余成功也不打扰；GUI 文案说明兜底补漏中、页数齐无需重跑）、`stage="云端解析"` 状态行 + 30/60/120/240s 稀疏心跳（写明「静默属正常」）、云端调用返回后**立即** `_flush_ocr_usage`（引擎 `take_usage` 排空，路由再 drain 不重复计数）。



`pipeline.generate(output_dir, filename, pages, GenerateOptions, progress_cb) -> {md, txt, report}` 是唯一入口（main.py `run_output` / GUI 缓存重输出 `_reoutput_one` / `save_markdown_output` / `save_txt_output` 全部走它——重输出多格式选中时**只 generate 一次**，md/txt 从单次结果落盘；2026-09-05 优化，原逐格式各跑一次整管线）。

```
db 页记录
 → ① collect     _collect_page_blocks（沿用）+ 完整性预检（pending/error 计数）
 → ② page_polish 逐页选优（ocr_md_text > words重排 > ocr_text）+ 内容 hash（缓存 key）
 → ③ evidence    前40页宽松捞候选（宁滥勿缺，LLM 甄别；目录页候选跳过不与 toc_text 重复）
 → ④ llm_structure 查缓存 output/structure_cache/{hash}.json → miss 则多层 LLM cascade
                   （每层单次硬超时 120s，到点不重试直接切下一层；卡片 `timeout_sec` 可放宽）
                   → 严格 JSON → 【确定性质检门】→ 不过门带反馈重试 ≤2 → 仍不过降级
 → ⑤ assemble    锚点切章（校验与切章共用 match_title_in_pages）+ 字数守恒 ≥95%
 → ⑥ render      clean_publish_markdown 唯一出出口（R3.5 云端 HTML 表格 / R3.6 本地 <fcel> 方言 → markdown 表格）
                  → 图片收口 resolve_own_image_refs：缺文件的引用整条删（MD 不留死链）
                  → MD（front matter + 结构化目录 + ch-NNN/页锚点）+ TXT(纯文本)
                  → 【硬交付线】三绿=pass 成品（守恒/结构/识别完整）；不达标标「需复核」
```

- **结构模式**（report.structure_mode）：`llm`（质检门过）/ `no_chapters`（合法性核查过）/ `glm_headings`（降级，GLM ## 标题切）/ `single_chapter`（无任何结构，标「需复核」）。
- **兜底链（永远出书）**：LLM 全败 → GLM 页标题切章 → 整本一章；识别未完成页 → 「⚠️ 识别失败（页 N）」引用块 + 事件 `recognition_incomplete`。
- **结构分析可见性**（2026-12-05）：④ 开始即发 `[STATUS] step=结构分析`；每层发 `[EVENT] llm_layer`（start/ok/timeout/fail/skip）进前端日志，超时事件明确写「硬切下一层」；GUI 心跳 240s 后每 60s 续报，并显示当前阶段与模型（不再停在 240s）。
- **缓存**：outline 缓存 key = `sha256(file_path + 每页(page_num, content_hash))`——re-OCR 后自动失效，纯重输出命中（二次零 LLM 调用，C2 有回归锁）。**降级结果也缓存**（2026-08-27）：条目带 degraded/degradation/gate_forced 字段，`polish.DEGRADED_CACHE_TTL_SEC`(6h) 内复用零 LLM、过期当 miss 给恢复后的 LLM 重试，正常条目永久有效（`outline_cache_usable` 单点判定；tests/generation/test_degraded_cache.py 锁三态）。
- **成品归属**（10-07）：CLI/GUI 共用 `core.output_identity.output_target`，来源规范化路径持久分配书名；占名时追加稳定摘要后缀。同来源生成与元数据写入受 OS 文件锁保护；生成先落 staging 临时目录，选中格式产出后才发布。`output/.output-ownership/index.json` 记录来源、页指纹和各格式 SHA-256；output=done、指纹与成品均匹配才缓存。无归属旧成品保留，首次重生成另取名。索引损坏显式失败。
- **report dict** 不默认落盘，质量信息走前端日志（GUI `[EVENT]` 协议 + 标红）；CLI `--save-report` 可选落盘。
- **内容质量 vs 就绪度**：`report["content_quality"].tier`（良好/一般/建议复核）与 `.readiness`（目录死链/超长行/空节/脚注与圈码计数，`core.quality_scan.scan_readiness`）**只进报告与 `review_reasons` 提示，不进 `delivery_verdict`**——存量书不因口径变化被自动改判（既有硬契约，新增判死指标一律先解除该约束）。

- **操作纪律（11-24 事故后固化）**：① **失败即停手**——云端解析卡住超过 12 分钟就切本地链（xiaomi-ocr），不再往云端塞新任务；官方**没有取消端点**（DELETE 实测 405/404），超时的僵尸任务只能等服务端回收，堆积会形成正反馈。② **探针按需 + 预算**——平时零云端请求，只在判定卡住时探 1 次，两次间隔 ≥30 分钟、每天 ≤6 次；固定频率探测在服务端拥堵时是净负担。③ **切换按人工执行**——批次看门狗是**个人临时脚本，不纳入项目**（2026-11-25 从仓库移除）；需切链时手工重启批次（DB 里已识别页不重复花额度）。④ **判卡住只看批次日志**（最后一条「MinerU 云端解析开始」之后没有完成标记），不看 DB 的 processing 行（跨批次陈旧状态会误报）。⑤ **归因三步**：同一 key 成功过 ⇒ key 没问题；换 key 同为 pending ⇒ 服务端；再考虑账号 / 配额 / 网络。详见坑点 59/60/61 与 docs/mineru_incident_2026-11-24.md。
- **实测吞吐（11-25 云端恢复后）**：1090 页 8 分钟（切 6 块）、2578 页约 4 分钟、385 页 2 分 52 秒（178/179 页成功）→ 约 120~160 页/分钟；剩余 411 本约 20~25 小时。

### 确定性质检门（core/generation/llm_structure.py quality_gate）

- no_chapters 合法性核查：LLM 判无章节但证据含目录页/结构词≥3 → 判定矛盾，强制重试（堵漏洞）。
- 命中率：outline 每条 title 须 norm 命中实际页行（排除目录页）；<60% 不合格，带反馈重问。
- 单调性：level≤2 page_hint 须单调不减；Sanity：章数 ∈[1,120]，总条目 ≤300。
- 起始层逐轮轮转（2026-08-27：`chat_json(prefer_layer=attempt)`，第 k 轮从 cascade 第 k 层先上——弱模型反复产出不合格 outline 时强层才有出场机会；providers 全败按一圈绕回）。重试 ≤2 仍不过 → 降级 + 报告记 degradation + 标「需人工复核」。

### 切章与守恒（core/generation/assemble.py）

- 锚点切章：章条目经 `match_title_in_pages`（与校验共用）找首个命中行；两行拆分标题（「第一章」+「绪论」）拼接再匹配；未命中条目内容归前章，**不造占位章**；首锚点前 → 前言章；`back_matter_start_hint` 须 ≥60% 页位才可信 + `_is_back_matter`（text_utils 保留）命中点起 → 附录章。
- 切片语义：下一章锚点页的 [0,锚点行) 归前一章（锚点在行 0 时整页属下一章）。
- 守恒口径：分母 = 非错误、非空白、非目录页（宽松 ∪ LLM toc_pages）、非图表占位页的字符数；<95% 先把被跳过页追加进相邻章重算 → 仍不足尾章收编 → 仍 <95% 标「需复核」但照常出书。
- 无 outline：GLM 页 level≤2 标题切章（norm 去重）；再无 → 整本一章。
- **书名归一**（`core/generation/title.py`）：`resolve_book_title(filename, llm_title)` 定书内显示书名——① 结构恢复 ④ 的 LLM 本就要求输出 `book_title`（此前被丢弃，现透传并随 outline 缓存持久化，零额外调用）；② 规则清洗去下载站/格式/ISBN/编号/副本序号噪音，保留「第X版」「卷（2）」；③ 原名兜底，绝不出空书名。校验：LLM 书名须过 `is_sane_title`，且**丢了版本信息**（清洗版包含它）时不采信。只影响 front matter 的 `title`/md·txt 兜底标题/`report["book_title"]`，**输出文件名与 book id 仍按源文件名**（归属稳定）。
- **封面（已下线，2026-12-10）**：`core/generation/cover.py`、pipeline `_resolve_cover`、`GenerateOptions` 的封面参数、`BATCH_OCR_COVER_AI`/`BATCH_OCR_COVER_FONT` 环境变量与 `<output>/assets/covers/` 缓存一并随 EPUB 生成删除；封面由承接精排版的外部 agent 基于 MD 自行制作。

### output 目录布局（产物根 = CLI/GUI 的 `--output`）

- 成品：`books/markdown/{name}.md`（同目录 `images/` 是它引用的图片副本，移走即缺图）、`books/txt/{name}.txt`；旧布局 `{markdown,epub,txt}/` 首次调用 `output_target()` 时自动迁移（同名不覆盖；历史 epub 目录只保留不再产出）
- 资产：`assets/images`（内容哈希共享库，MD 的图源）
- 状态：`batch_ocr.db`(+wal/shm，GUI/CLI 共用，**动之前先退出程序**)、`structure_cache/`(LLM 大纲缓存)、`usage/`(用量记账)、`.output-ownership/`(归属索引 + 每源一个 lock，锁靠 msvcrt 字节锁、占位文件可清)
- 人工：`_custom/`（`校对版/` `纯净版/` `cleaned/` 手工整理稿）、`quality_audit/`（审计留档，docs 引用）
- 可删：`__pycache__`、`.output-ownership/*.lock` 中 ≥7 天未动的；禁删：`markdown/images`（md 的图）、`assets/images`（导出源）、`batch_ocr.db`
- 根目录 `_README.txt` 是同一份口径的本地副本（`output/` 被 .gitignore，不进 Git）

## 关键文件

| 文件 | 作用（何时读） |
|---|---|
| `core/generation/pipeline.py` | 六阶段编排 + GenerateOptions + 报告契约（改输出流程、生成预算起算与 `report["generation_budget"]` 时读） |
| `core/generation/providers.py` | LLMLayer/LLMCascade 多层 LLM 级联 + load_struct_layers（配结构层/层降级逻辑）；进程级共享限流（base_url+model，收紧不换对象）、额度/鉴权/缺 Key 层冷却、整本预算 deadline（改 LLM 调度/超时/冷却时读） |
| `core/generation/llm_structure.py` | recover_structure + quality_gate + match_title_in_pages（结构恢复/质检门）；定位器带 `pb["_norm_lines"]` 行归一化懒缓存——质检门逐条目与切章逐锚点共用同一批页块，每行只归一化一次（2026-09-05） |
| `core/generation/evidence.py` | 前40页证据收集 + is_toc_page_loose（导入自 text_utils） |
| `core/generation/assemble.py` | 锚点切章 + 守恒 + delivery_verdict（硬交付线） |
| `core/generation/polish.py` | 逐页规整 + outline 缓存（compute_cache_key/load/save） |
| `core/generation/render.py` | **MD 体例唯一出口**（2026-12-10 S9）：`render_markdown` 写 YAML front matter + `## 目录`（由结构化 chapters 生成，`<!-- toc:begin/end -->`）+ `ch-NNN`/章内 `ch-NNN-MMM` 锚点，自检「每条目录链接都有锚点」不过则不输出目录；`render_txt` 直出纯文本（strip_markdown 去 front matter/注释）。改 MD 体例、目录、锚点、元数据字段时读，契约见 `docs/md-generation-paradigm.md` |
| `core/generation/title.py` | 书名归一 clean_book_title/is_sane_title/resolve_book_title（改书名清洗规则、LLM 书名采信口径、排查「书名还是脏的」时读） |
| `core/text_utils.py` | words_to_markdown / clean_publish_markdown（**R1-R16 唯一清洗出口**；R0b 结构注释 `<!-- page/toc -->` 整段隔离；R3.5 `html_table_to_markdown`、R3.6 `xiaomi_table_to_markdown`、R3.5b/c 云端裸路径与占位标记；R14 无定义脚注回退圈码、R15 页眉页脚、R16 超长行重排）；**公式定界与保护**（2026-11-29，坑点 86）：入口 `delimit_bare_latex`（`\(..\)`/`\[..\]` 归一、裸残片包 `$`、清 `latex` 标记）→ `hold_math_spans`/`release_math_spans` 占位隔离（`\ue000N\ue001`），R10 的 `_strip_latex_residue` 只处理区间外；改清洗规则/公式消失/公式被包错时读；**自有图片引用**（`images/<sha>`，坑点 46）：R3 先摘引用占位再放回、`own_image_names`/`rewrite_own_image_refs`/`resolve_own_image_refs`（按资产目录收口）/ anchor_chapter_sections（章内小节锚点 ch-NNN-MMM）/ strip_markdown（TXT 去语法，含 front matter/注释）/ is_toc_page_loose / _merge_cross_page_paragraphs（旧结构规则已删） |
| `docs/md-generation-paradigm.md` | **MD 体例契约**（2026-12-10，2026-12-26 补 §九 EPUB 转换）：front matter 字段（空串省略）、`ch-NNN` 章节 ID 与锚点空行规则、`<!-- page:N -->`、`## 目录` 边界注释、R1-R16 顺序与幂等约束、Pandoc 转换规则。改 MD 格式、做精排 EPUB、写转换器时读 |
| `scripts/build_epub.py` + `scripts/epub_style.css` | **新体例 MD → EPUB3 转换器**（2026-12-26，Pandoc 路线）：`--check` 调 EPUBCheck 5.3.0（tools/epubcheck，中文路径自动复制 ASCII 临时目录）；预处理去生成目录、按目录深度重排标题层级、`<a id>`→标题属性、page 锚点→pagebreak+page-list、HTML 表残片/伪链接安全化；精排 CSS。改 EPUB 转换规则、排版样式、排查 EPUB 结构时读；配套 `tests/test_build_epub.py`，契约见 `docs/md-generation-paradigm.md` §九 |
| `core/output_manager.py` | save_markdown_output + _collect_page_blocks（页面收集不变量） |
| `core/page_integrity.py` | **页完整性校验单一出口**（2026-11-25）：`check_page_integrity` 只读检测漏页（缺行/越界/重复/乱序）、未归位（本次成功页没落成 done）、假成功（done 空正文）、残留失败标记（done 仍挂 ocr_failed）；main 识别收尾自动清标记并告警、输出前预检与 GUI 重输出护栏共用。改「漏页判定」「去标记」时读，配套 `tests/test_page_integrity.py` |
| `core/account_gate.py` | **账号级上传闸门**（2026-11-26）：按「引擎+账号」的进程级 `BoundedSemaphore`，容量默认 1 = 同一账号任意时刻只有一个任务在飞（提交→轮询→下载全程占位，同线程可重入）。排查「为什么还在同时上传多个文件」「串行上传失效」时第一个读这里；配套 `tests/test_mineru_api.py::AccountGateTests/AccountSerializationTests`、坑点 77 |
| `core/engine_lanes.py` | **文档级上传窗口 / 书级暂停 / lane 基元**（2026-11-26）：`DocumentWindow(account)` 提供 `book()` 书级独占与 `map()` 块级 barrier/sliding 并发（块并发被 `account_gate` 的在飞上限封顶、书原子）；`PauseController` 管 `.pause_signal` 书边界暂停；`OutputPool` 出书解耦且暴露线程安全 `pending`（改出书并发/排队展示时读）；`read_engine_manifest/resolve_card_for/group_files_by_card` 支撑按书选模型。**卡片接口协议单一事实源（2026-12-08）**：`card_api_protocol(card)` 返回 `orchestrator/local/doc_async/openai_chat/layout_parsing/unknown`（显式 `extra.api_protocol` → 内置 id → 引擎绑定 → URL 形态），`url_host()` 供主机判定；判定不出必须 `unknown`，**禁止兜底 layout_parsing**。**旧卡片 id 兼容单一出口（2026-12-29）**：`LEGACY_CARD_IDS` / `canonical_card_id()` 把 `paddleocr-vl-1.6` 归一到 `paddleocr-vl-1.8`，白名单/协议/Key 表/自动池去重共用。改上传并发、暂停语义、按书选模型、加新引擎/新卡片协议时读，配套 `tests/test_engine_lanes.py`、`tests/test_card_protocol.py` |
| `core/runtime_paths.py` | **冻结态/源码态路径单一出口**（2026-12-05）：`is_frozen()` / `resource_root()`（`_MEIPASS`：prompts、图标、默认模板）/ `writable_root()`（EXE 同目录：`.env`、config、model_cards、output、信号文件）/ `default_output_dir()` / `ensure_runtime_files()`（首次运行只复制默认模板，已存在文件绝不覆盖）。源码态两者都等于项目根，行为不变；改打包路径、排查「EXE 读不到 Key/配置」时读，配套 `tests/test_runtime_paths.py` |
| `scripts/package_release.py` | **独立项目文件夹打包入口**（2026-12-05）：把开发版源码复制到 `D:\projects\安装包构建\BatchOCR-v2026.12.05\src`（排除 `.env`/`output`/`vendor`/`tests` 等），再在该副本内跑 PyInstaller，最后打顶层为 `BatchOCR-v2026.12.05\` 的 zip；开发版只读、不搬不删。改打包流程、重建 Release 资产时读 |
| `core/auto_dispatch.py` + `main.py` | 自动云端分派、已提交任务状态和识别回退（改自动分发/云端重试时读；`auto_dispatch.lane_order` 为生效源；提交账本：`_make_submission_sink` POST 前预留 / `_finalize_submission_records` / `_recover_cloud_submissions`；缺页兜底：`_write_document_pages(page_engines=)` / `_try_document_chain` / `_rescue_with_document_fallback(skip_engines=)`；坑点 75/76/90） |
| `server.py` + `tests/test_server_jobs.py` | **FastAPI 异步任务服务**（2026-12-14 重写）：`create_app()` 工厂 + lifespan 每实例独立 registry/executor/owner/心跳；`output/api_jobs/api_jobs.db` 存 job 与 `api_jobs`/`api_idempotency`/`api_service_leases`；重启只把旧 generation 的 pending/running 收口 interrupted、不重跑；worker 用 generation + 预期 status 写 state，单任务 db 在 finally 关；POST 可选 `Idempotency-Key`（同 key 同请求复用、不同请求 409），错误统一 `{detail,error_type}`，结果索引要求 ≥0。改 API 状态/租约/错误契约时读。**12-14 加固**：`_lease_ok` 校验 `expires_at > now`；worker 捕获 `_LeaseLost` 后按 generation+expected_statuses 自收口 interrupted（不再依赖一次性 sweep）；心跳续租异常记日志下周期重试，不杀线程 |
| `docs/CONTEXT_PITFALLS.md` | OCR 路由、云端提交、质量门和生成/交付的历史问题与回归约束（改这些路径前读） |
| `core/output_identity.py` | OutputTarget/output_target：CLI/GUI 成品归属、命名、锁、暂存发布及指纹缓存（改同名输出、缓存/并发生成/重输出时读）。**改清洗/渲染规则必须 +1 `OUTPUT_RULES_VERSION`**（进指纹，否则规则修了已有书重输出仍报「已跳过」，见坑点 43）。★`_file_lock` 用 `_open_lock_handle` 打开锁文件，对 Windows 瞬时 EACCES 短重试（workers>1 并发出书必现，坑点 87）。★**外部 Agent 绕过本程序直改成品 MD** 会使 sha256 与归属指纹不符，下次本程序重输出会从 DB `ocr_text` 重新生成并原子覆盖外部精修（且外部精修不回写 DB） |
| `core/cloud_doc_base.py` | **云端文档级引擎公共基类**（2026-12-25）：`BaseCloudDocumentEngine`、`ThreadLocalSinkMixin`、`PendingAbortTracker`、`make_cloud_session(trust_env=False)`、`seconds_until_next_local_midnight`、`_chunk_fits_upload` 单次导出（新增/重构云端文档级引擎必读，配套 `tests/test_cloud_doc_base.py`） |
| `.trellis/spec/backend/ocr-engine-onboarding.md` | **OCR 引擎准入权威规范**（2026-12-25）：准入条件、接口契约、九大强制基础规范、10 处注册清单与离线必测矩阵（新增/重构任何 OCR 引擎前必读） |
| `core/mineru_api.py` | MinerU 云客户端：ZIP→`_parse_zip_with_images`（图块落 `![](images/<sha>)`、只取被引用的图）、`_store_images`（按内容哈希落 `<out>/assets/images/`，共享库、认魔数拒坏图）；file-urls/batch 上传→轮询→ZIP→content_list 按页切分（≤200 页/块）；多块**并行**上传/轮询（`MinerUClient(max_concurrent)`，adapter 接线默认 2，2026-09-05——大书整本文档级不再串行叠加等待）。**公式取值口径**（2026-11-29，坑点 86）：`_NON_TEXT_KEYS` 剔除 `text_format`/`path`/`latex`/`equation` 等结构字段，`_walk_text` 遇 `latex` 字段输出 `$..$`、块级 equation 去 `$` 后再套 `$$`（防 `$$$`）；改 MinerU 解析/排查「公式没定界符或粘着 latex 字样」时读 |
| `core/mineru_cloud_adapter.py` | MinerUCloudEngine：文档级引擎（document_level），usage 按文档一条（extra.batch_pages） |
| `core/unisound_async_adapter.py` | **云知声异步文档解析**（2026-12-01；2026-12-03 修页映射；2026-12-09 改官方 model）：上传→建任务→轮询→按页回填；`normalize_base_url` 去尾段 `/v1`、`normalize_model` 把 U2-OCR 权益名归一为官方 `u2-ocr`（显式其他模型原样保留）、`_CODE_TO_TYPE` 含 `100110→quota_error`（5 小时上限走 1800s 冷却而非永久判死）、`endpoint_urls` 给 GUI 探针与适配器统一带 `/v1` 的 URL。**`pages_from_json()` 递归遍历 JSON 所有节点**：真实结果的 `page_number` 大量藏在 `content[i]` 内层（100 页只有 7 个顶层块），只遍历顶层会把 526 页解析成 82 页（坑点 93）；无页码节点继承祖先页码、同 id 段落去重。改云知声端点/模型/页映射或排查「云端 Success 但页少/100105/100301」时读，配套 `tests/test_unisound_async.py` |
| `core/paddleocr_vl_cloud.py` | **PaddleOCR-VL AI Studio 文档级云卡**（2026-12-01，可手动/可进自动池；12-29 `DEFAULT_MODEL` 升到 `PaddleOCR-VL-1.8`）：25 页切块、500/503/504 重试（2/4/8/16/32s）、JSONL `layoutParsingResults` 按页映射、图片落 `assets/images/<sha>`；Token 只读 `PADDLE_AISTUDIO_TOKEN`。改飞桨云端解析/排查随机 500/页映射时读，配套 `tests/test_paddleocr_vl_cloud.py` |
| `core/somark_cloud.py` | **SoMark 文档级卡**（2026-12-01，可手动/可进自动池）：同步优先、超时/大文件转异步、≤300 页/块、`pages[].page_num` **0 基**映射、1108/1123 `quota_error`、1131 按 `/usage` 剩余今日/月度预算切片不盲锁午夜（坑点 94 修正）；Token 只读 `SOMARK_API_KEY`。默认进 `auto_dispatch.lane_order`，同时按用户要求作 Xiaomi 前置替代（`fallback_order` 第一项、`early_document_fallbacks`），但不进 router 逐页链；改 SoMark 解析/错页/救援顺序时读，配套 `tests/test_somark_cloud.py`、`tests/test_somark_fallback.py` |
| `core/teleocr_cloud.py` | **天翼星辰 TeleOCR-Parse（8000400022）文档级云卡**（2026-12-13，**手动可选、不进默认自动池**）：`doc_async` Pull（POST `xingchenOcr/multimodal` return_mode=1 拿 requestId → GET `asyncResult/query` 轮询）；`data.words_result` 是 array、`page_id` **0 基**映射回原书页；1 QPS（提交与轮询共用 `RateLimiter(qpm=60,max_concurrent=1)`）；**提交前按编码后 ≤10MB 二次细分块**（`_bounded_chunks`/`_split_oversized`，两侧独立、单页超限明确 bad_request）；额度类错误冷却到次日零点；**双账号 Key 池（2026-12-13）**：`.env:TELEOCR_API_KEYS`(逗号分隔) → 回退 `TELEOCR_API_KEY` 单把；**owner_key 绑定**（submit 用哪把 query 用哪把，Pull 任务属提交账号）；只在 auth/quota 故障按实际 Key 判死切下一把，key_switched 时引擎不整体冷却（全池耗尽才次日零点冷却并次日复活）；全局仍单 limiter 1 QPS 串行（不提速）；**提交必须 `html_escape=False`**（官方默认 True 会把表格返回成 `&lt;table&gt;` 字面串，交付 MD 无法渲染，2026-12-13 真实端到端实测）；卡片 `teleocr-parse` 需在 `engine_lanes` 登记 5 处白名单（`ADAPTER_CARDS`/`ADAPTER_ENGINES`/`AUTO_DOCUMENT_CARDS`/`_BUILTIN_PROTOCOLS`/`_AUTO_CARD_KEY_ENV` + `_DOC_ASYNC_HOSTS`）。**提交前账本预留（12-14，`_reserve_chunk`→sink→POST，账本失败禁止上传）**；改 TeleOCR 解析/页映射/QPS/超限切块时读，配套 `tests/test_teleocr_cloud.py`。**12-14 加固**：确定性提交失败（bad_request/auth_error/quota_error 等）经 `_finalize_submission_records` 收口 lost 释放页预留，瞬时失败保持 unknown；`abandon=True` 用于整块放弃 |
| `core/ocr_judge.py` + `core/jev_sampling.py` + `main.py::_ocr_worker` + `gui.py::_handle_event` | **MiniCPM-OCR-Jev 块级判分 + 旁路抽查**（2026-12-01 手动判分，2026-12-03 接逐页成功路径）：`score`/`score_best` 只接受 bbox 块；整页图（长边>2000/像素>2M）或文本>6000 字直接拒绝。默认 `ocr.judge.enabled=false`，开启后 `judge_config`/`sample_blocks`/`judge_and_store` 按 5%/每本 20 块裁块判分写 `ocr_judge_scores`，发 `[EVENT] jev_summary` 给 GUI 结果面板/结算页显示「建议复核」；失败只 WARN、不改页状态；**不写 config.yaml/model_cards.json**。改抽查开关/预算/摘要或排查「Jev 没跑」时读，配套 `tests/test_jev_sampling.py`、`tests/test_judge_tab.py`；**2026-12-04 起支持自选模型**：`models_url/list_models`（GET `/v1/models`，`data[].id`）、`extra.mode=jev|generic`（generic 要求返回 `{"prob_yes":0~1}`，缺字段抛 `invalid_response` 不静默 0 分）、多卡取第一张启用的**非 page-review** 卡；改判分模型/协议/多卡时读，配套 `tests/test_decision_models.py`；GUI 编辑器「模型 ID」下拉直列结构层已配模型（`gui._llm_model_options`/`_struct_model_by_id`），选中即自动带出 Base URL 与 Key 环境变量，不用重新填（2026-12-04）；`resolve_card_ref` 仅作旧卡 `ref` 的兼容 no-op；改判分模型选择时读；**2026-12-08 判分协议按模型能力自洽**：`resolve_judge_mode(model, declared)` 返回 `(mode, source)`——显式 `generic` 永远尊重，声明 `jev` 但模型不在 `JEV_NATIVE_MODELS`（目前只有 `MiniCPM-OCR-Jev`）时自动降级 `generic`（source=`auto_downgrade`，`build_judge_client` 打 WARN），`judge_settings` 额外暴露 `mode_source`；配套 `tests/test_judge_mode.py` |
| `core/page_review.py` + `main.py::_submit_page_review` + `gui.py::_handle_event` | **完结后页级复核**（2026-12-03）：整页图 + 该页 OCR 文字交给通用 VLM（默认 TokenRhythm `mimo-v2.6-flash`，`reasoning_effort=none`，Key 只读 `.env:TOKENRHYTHM_API_KEY`），抽 10 正文页、等距可复现；报告落 `<output>/books/review/<stem>.md`。**只出报告**：不写 pages、不改 status/交付判定；缺 Key/网络/解析失败只 WARN。主流程在 `_run_output_target` 末尾提交到 2 线程池，`_drain_page_reviews()` 在批次收尾等 180s；发 `[EVENT] page_review`，GUI 日志/结算页显示「疑似 X 页」，疑似占比 ≥0.3 才弹通知。默认开（`_PAGE_REVIEW_CFG` 导入时为关，只有 `main()` 的 `_init_page_review(cfg)` 打开，防测试误打真实 API）。改复核口径/抽页/提示词时读，配套 `tests/test_page_review.py`；**2026-12-04 起模型/端点/抽页数/阈值由 `judge_cards[id=page-review]` 提供**（`review_settings(config, cards)` 优先读卡、缺键回落 config.yaml，`main._init_page_review(cfg, cards)` 传卡），GUI「模型」页第一屏可编辑且永不写 config.yaml；2026-12-04 起模型下拉同判分卡：直列结构层已配模型、选中带出 Base URL/Key 环境变量 |
| `core/desktop_notify.py` | 托盘气泡通知（Shell_NotifyIconW NIF_INFO）+ Notifier 限流策略（改通知口径/样式时读） |
| `core/tray_icon.py` | pystray 托盘图标封装：菜单（显示/退出）、气泡 hwnd·uid、图标用项目 QQ_...ico（改托盘行为时读） |
| `core/ui_icons.py` | UI 图标渲染：取系统图标字体（Segoe Fluent Icons → MDL2 兜底）按主题色光栅化成 PhotoImage + 缓存，emoji→图标字形映射（`NAMES`/`EMOJI_TO_ICON`/`tk_icon`/`glyph`/`split_emoji`）；字体缺失 `available()` 为 False 时所有调用方退回纯文字（加图标/换图标/排查图标不显示时读，见坑点 28） |
| `core/single_instance.py` | 单实例锁：命名互斥体判重 + 命名事件唤起（重复点桌面图标 → 唤起已有进程，不另开） |
| `core/xiaomi_ocr_adapter.py` | **Xiaomi-OCR-0 本地引擎**：vendor 资产，`local_server=True`；available 只探健康，can_start 检 auto_start/三资产/失败冷却30s；ensure_server 防重复子进程；实例锁串行推理；finish_reason=length 拒绝残文且错误账本保留 token（改本地引擎/响应完整性/冷启动时读） |
| `scripts/smoke_xiaomi_engine.py` | Xiaomi-OCR-0 端到端冒烟：走 `main._create_ocr_router` 真实装配路径跑一页，打印 primary/fallback 链/路径存在性/耗时/输出头——换引擎后先跑它 |
| `core/auto_dispatch.py` | **自动分发引擎（编排层）**（2026-11-26 建，2026-12-14 改缺页换家）：`AutoDispatchEngine` 按候选顺序只提交尚缺页，聚合 `pages` / `page_engines` / `errors` / `submission_ids` / `submitted` / `tried` / `tried_engines`；首家 unknown/partial 不再停，`cancelled` 是唯一停止边界；`active_engine_id`/`billing`/`chunk_pages` 保留真实计费口径。改分发顺序、排查云端选择/重复提交保护时读，配套 `tests/test_auto_dispatch.py`、`tests/test_gui_auto_dispatch.py` |
| `core/ocr_router.py` | 引擎路由/降级、DPI、document_level、本地预热；两条逐页链接受健康或可启动引擎。share_worker_state 共用账本与同主引擎熔断；切换文件前绑定旧引擎记录，半开仅1个探针（改路由、并发记账/熔断/冷启动时读） |
| `gui.py` | Tkinter 主界面：**处理历史台账**（2026-11-27：`history_*` 纯函数 + `history_read_ledger`/`history_read_logs` 只读查询、`_build_history_tab` 8 列 + 搜索防抖 + 筛选 + 分页 + 详情 + 只读三件套、四态；2026-11-28 新增 `history_read_export_rows`/`history_export_row`/`history_export_csv_text` CSV 工作清单导出（当前筛选全量行、UTF-8 BOM、只读库），主界面按钮分区为「处理流程 / 并发」两张卡、导入区「开始前跳过已完成的书」（改历史导出/按钮布局时读，配套 `tests/test_history_ledger.py`）；数据源 `output/batch_ocr.db` 的 `files` 表，旧 `.gui_history.json` 仅「旧批次」只读展示；改历史页/台账查询时读）；用户清单/导入栏/结算页（`settlement_snapshot` 快照渲染 + 「完成记录」入口）、批次完成效果面板（`_refresh_result_panel`）、OCR 精度区（`_build_precision_section`/`_render_precision_section`/`_save_precision_settings`，模型通用，跟随 OCR 槽位）、图标体系（`_icon` / `_btn(icon=)` / `_section(icon=)` / `_caption` / `_inline_icon` / `_titled_box` / `_plain_btn` / `_add_tab`；日志 emoji 由 `_append_log` 按 `split_emoji` 分段打 `icon` tag 换字形）、批次完成态（改队列交互/结算页/导入栏自动清空/完成面板/精度设置/加图标/改工作模式时读）；**多批次批次页签**（`_build_batch_tab`/`_start_batch`/`_launch_batch`/`_run_batch_task`/`_stop_batch_task`/`_drain_batch_queue`/`_tick_batch_panel`——改批次面板、并发上限、批次日志前缀时读） | ★**工作模式已合并（2026-10-11）**：原「标准流程 / 自定义」两个单选已删除（`mode_var`、`_on_mode_change` 一并移除），改为常驻勾选；2026-11-28 起「处理流程」区只留 `文本识别` / `文档生成` 两个环节勾，`强制 OCR（跳过可复制文本）` 移到「并发与重跑」区（仍在文本识别环节生效，对应 `--force-ocr`；不勾文本识别时置灰）；2026-11-30 起两个识别方式开关（`已有结果也重新识别`/`--force`、`强制走 OCR`/`--force-ocr`）缩进挂在「文本识别」名下，左右各一张卡（左「处理流程」含产出格式 2×2，右「并发」含分发池与「本次生效」页脚条）；两卡 4 行控制项（文本识别组/文档生成 ↔ 方案/三个旋钮）按 30px 定高逐行对齐；`_run_process` 直接按勾选取 stages；不勾「文档生成」时「产出格式」整组置灰、`_run_process`/`_batch_stages_formats` 不再收集 formats（旧版会弹「已勾选输出格式但未启用[文档生成]」并中止，与「只跑识别」冲突）。历史条目改存 `stages` 列表，旧条目（只有 `mode`）由 `_entry_stages()` 还原为全流程——**绝不能还原成「一个都没勾」**，否则「重新入队」一点就报「请至少选择一个环节」；**连接测试按协议分派（2026-12-08）**：`card_probe_plan(card)` 把卡片协议落到具体探针（paddle=`GET /jobs/<假id>`、somark=`POST /usage` 表单、编排层只列池内各卡协议/适配器），判不出协议时明确提示补 `extra.api_protocol` 而不再瞎打 layout_parsing；判分卡切换模型时 `_set_card_model` 同步写 `extra.mode` 并在行上显示协议 |
| `scripts/regress_v2.py` | §8 回归验收（108 本口径，K6 门槛） |
| `docs/CUDA_ENV.md` + `scripts/cuda_report.ps1` | **CUDA/GPU 环境地图 + 一键体检**：GPU/驱动、llama.cpp CUDA 后端与运行时位置、`vendor/models` 下各本地 VL 权重、4 个 Python 解释器各自 torch/onnxruntime/paddle 的 CUDA 状态、装新模型走哪条路（GGUF→llama.cpp / HF→哪个 CUDA venv / ONNX-gpu）、6GB 显存预算与坑点。**装新模型、排查「GPU 没生效」、换机器时先读它 + 跑 `scripts\cuda_report.ps1`，不要全盘乱找**。★脚本路径以 `$PSScriptRoot\..\vendor` 解析（10-08 修：此前写死已废弃的 `D:\tmp\hyocr15\llamacpp\rt`，导致每次误报"hunyuan-ocr 会不可用"）；**枚举 gguf 走 cmd 口径**，本机 PowerShell `Get-ChildItem -Filter *.gguf` 会静默漏目录 |
| `docs/xiaomi_ocr0_feasibility.md` + `docs/engine_retention_plan.md` | **引擎迁移预案（待执行，未改代码）**：① Xiaomi-OCR-0 接入评估（已核实 0.8B/Qwen3.5-VL、OmniDocBench 96.83、必须走 llama.cpp GGUF、改动点定位到行、GLM 退役面）；② PaddleOCR vs HunyuanOCR 留卸决策（实测全历史 hunyuan 仅 1 页 / paddleocr 365 页、显存互斥、每批次 20~105s 预热开销）。**换主引擎、退役 GLM-OCR/hunyuan、卸载引擎前必读** |
| `model_cards.json` | struct_cards（结构层）+ visual_cards。★结构层换模型/换端点后先探针验「content 非空且可解析」（200 不算数，坑点 62）；★降级缓存 6h TTL，救回降级的书要先挪走缓存再 `--stages output --force`（不烧 MinerU 额度，坑点 62） |
| `config.yaml` | ocr.engines 档位 |
| `AGENT_WORKFLOW.md` | AI Agent 通用工作流规范（项目固化权威副本，AGENTS.md 顶部有摘要接线）——判定任务 S/M/L 分级、五阶段流程、COMMIT-DISCIPLINE、push 门禁时读 |
| `docs/quality-audit-2026-10-07.md` + `.trellis/spec/backend/runtime-regression-contracts.md` | 质量审计/已完成修复及当前回归契约（改文本兜底、输出归属、引擎响应、并发记账与冷启动时读） |
| `tests/test_output_identity.py` + `tests/test_xiaomi_engine.py` + `tests/test_router_worker_state.py` | 四项修复的离线回归与并发断言（改上述运行契约后读并跑） |
| `scripts/audit_books.py` | 存量成品离线体检：只读扫 `output/books/markdown/*.md`，输出 review/warn 两级可 grep 清单到 `output/quality_audit/`（排查「这本能信吗」、改重复/残留判据时读；配套 `tests/test_audit_books.py`）。**11-10 起 DB 只读富化**：需复核书标「源文件缺失」（识别未完成/重复类没源就修不了，18 本 ⚠️ 书只有 1 本源在盘）、报告末尾附「未完成书清单」（非 done 或有 pending/error 页，含源在盘标记，源缺失的排前面） |
| `scripts/health_report.py` | **项目健康度自检**（11-18）：只读、默认零网络、报告脱敏落 `output/quality_audit/health_<stamp>.md`；七组检查（解释器/Key/配置死键/**卡片协议自洽**/引擎资产/GPU/数据）+ `--probe` 免费鉴权探活（MinerU `/api/v4/quota`、结构层与决策卡 `/models`，**不消耗解析额度**）；死键清单把坑点 36 编码成可执行检查。**卡片协议自洽（2026-12-08）**：`check_card_protocols` 逐卡查协议可判定/有适配器/Key 可解析（顶层→`extra.api_key_env`→内置映射 `_CARD_KEY_ENVS`），决策卡查 jev-generic 自洽、是否还引用已删除结构层；`--probe` 再核对卡片模型是否仍在端点 `/models` 清单。换机器恢复、排查「Key 为什么没用」、改体检判据时读，配套 `tests/test_health_report.py` |
| `core/quality_scan.py` | **成品内容质量判据单一出口**（11-18）：`scan_markdown` / `classify` / `quality_tier`，交付侧（pipeline 写 `report["content_quality"]`，**不进 delivery_verdict**）与 `scripts/audit_books.py` 共用；改判据只改这里，配套 `tests/test_quality_scan.py` |
| `core/generation/metadata.py` | **版权页元数据**（11-18）：前 5 页抽作者/出版社/年份/ISBN，抽不到留空绝不猜；进 MD front matter 与 `report["metadata"]`（2026-12-10 起不再写 OPF）。改元数据抽取口径时读，配套 `tests/test_metadata.py` |
| `core/prompts.py` + `prompts/` | **提示词资产**（11-18）：`xiaomi_ocr`（直接生成正文）与 `structure_system` 两组 v1；首行版本头 `<!-- version:N｜日期｜说明 -->`；加载失败抛 `PromptAssetError`，调用方降级兜底、体检报失败；`scripts/prompt_eval.py` 只做快照 diff（**不做效果评估**） |
| `scripts/search_books.py` | **成品全文检索**（11-18）：FTS5 trigram，≥3 字走索引、2 字回退 LIKE，索引落 `output/.search/index.db`；本机 385 本/80145 段。另 `docs/RESTORE.md` 是换机恢复清单（vendor/.env/output 均不在 git） |
| `scripts/latex_delim_backfill.py` | **存量 LaTeX 定界符回填**（2026-11-29，坑点 86）：零额度零 LLM，对 mineru 页调 `delimit_bare_latex` 补 `$..$` 并清 `latex` 标记，`ocr_text`/`ocr_md_text` 同值写；默认 dry-run，`--apply` 才写库（自动备份 `output/batch_ocr.backup_before_latex_backfill.db`）。改公式回填规则、排查「老书公式还是残骸」时读 |
| `scripts/reoutput_books.py` | **存量成品从缓存重输出修复**（11-10）：选 audit 报告里重渲染可修的书 → 归档旧副本（可恢复搬移+MANIFEST）→ `main.run_output(force=True)` 重生成。零 OCR 额度零 LLM（源 PDF 不在盘也能跑，见坑点 56）。`--dry-run`（默认）只看计划；`--include-error` 带出 error 可恢复书；`--include-repeats` 带出重复块书（坑点 57 修复后）；`--formats` 默认 md,txt。跑完必须重跑 audit_books 复验 |
| `scripts/verify.ps1` | 一条命令验收：F821 唯一阻断项 + venv 依赖 + 混合行尾 + pytest 全量，显式固定两套解释器；`-Quick` 跳过 pytest（改完代码跑它） |
| `.gitattributes` + `.env.example` | 行尾口径（坑点 28）与现行 API Key 键名模板（换机器/重装时照着填，值只进 `.env`） |
| `main.estimate_batch_plan` / `main.format_batch_preview` | 批次前预览的纯估算与**单一文案出口**（改份数口径、切块书目展示时读；配套 `tests/test_batch_preflight.py`） |
| `core/task_errors.py` | **云端异步任务失败分类单一出口**（12-04）：`classify_task_failure(message)` 把轮询期 `failed` 的服务端文本归成 `quota_error` / `auth_error` / `sensitive_content` / `task_failed`，四家文档级引擎共用。改分类关键词、排查「额度耗尽为什么没冷却」时读，配套 `tests/test_task_errors.py` |
| `scripts/submission_recovery_report.py` | **云端提交账本只读盘点**（12-04）：列出 `ocr_submissions` 未收口提交，按引擎可恢复性/卡片是否还在/租约/尝试次数给 `recover`/`wait`/`lost` 建议。零网络、只读库；排查「29 条悬挂提交能不能捞」时读 |
| `scripts/data_anomaly_report.py` | **存量数据异常只读盘点**（12-04）：孤儿页（`file_id NULL/0`）、`done` 但正文为空、长期 `pending` 及对应书。注意空正文页大量是 `blank_skip`/`blank_inferred`（空白页正常标记，非缺陷）；清理前必读 |
| `docs/CONTEXT_STATUS_HISTORY.md` | **逐轮「当前状态」快照归档**（12-04 从 CONTEXT.md 顶部迁出，保持主文档 ≤300 行）。查「某功能是哪一轮加的、当时怎么验证的」时读；新状态写 CONTEXT.md 顶部，满 3 条再把最旧的追加到这里 |

## 配置

- **生成吞吐**（`config.yaml`，2026-12-05）：`batch.output_workers` 默认 2（1=严格串行，只影响出书池）；`generation.structure.budget_sec` 默认 300（<=0 关闭整本预算）；`generation.structure.layer_cooldown_sec` 默认 1800（0 关闭层冷却）。三项均缺字段兜底，无需迁移。
- **结构层**（`model_cards.json → struct_cards.layers`，env 兜底 `STRUCT_LLM_*`）：有序多层 LLM，逐层降级。
  - **现状（2026-12-23 统一口径）**：启用层、顺序、模型名与 `api_key_env` **一律以 `model_cards.json → struct_cards.layers` 为唯一事实源**（曾写死「L1 hy4 + L2 deepseek-flash」已过时，排障先看卡片）。L1 遇 content_filter 拒答由后续层接住，坑点 62⑥⑦。★**`reasoning_effort` 的接受度按模型而异、不按端点**（更正坑点 29②）：部分模型传 none → 400 `UNSUPPORTED_FIELD` 或 `REASONING_REQUIRED`；换模型后先探针实测，按模型实测值配，不按端点推断。
  - **推理模型关思考**：接受 `none` 的模型必须显式 `reasoning_effort:"none"`，否则 token 全烧在 `reasoning_content`、正文恒空（坑点 7）；**探针判据＝content 非空且能解析成 JSON，HTTP 200 不算通过**（推理模型 200 也能把正文烧没，见坑点 62）。
  - **Key 只存 .env（gitignored），绝不进 git 跟踪文件**。独立脚本必须先 `load_env()`，否则层判空全降级。
  - 未配层 → 降级出书（GLM 标题或整本一章），不假装成品。
- **引擎路由配置**（`config.yaml`；**唯一读取/写入出口 `core/ocr_chains.py`**，GUI 在「模型配置 → 引擎链管理」四页签里改，CLI 与体检复用同一解析）：`ocr.engines.fallback_order` 控制救援链顺序（默认 `somark-ocr→xiaomi-ocr→rapid-ocr`，卡片 id；SoMark 是文档级前置替代、不进 router 逐页链；**残留的 `glm` 短键仍会归一化后按「未构建成功」跳过**，老配置不必手改）；`ocr.engines.xiaomi.{enabled,preheat}` 控制本地 Xiaomi-OCR-0（preheat=false 则批次开始不预热，按需拉起）；`ocr.circuit_breaker.{failure_threshold, cooldown_seconds, max_cooldown_seconds}` 控制熔断（默认 5 次 / 30s 起步，反复熔断冷却翻倍封顶 300s）；`ocr.document_fallback_wait_seconds`（默认 120s）控制主引擎冷却/熔断时等待恢复的上限；`ocr.auto_dispatch.lane_order` 控制**自动分发**的云端顺位（默认四家，GUI 可编辑；`document_order` / 卡片 `extra.document_order` 仅旧配置兼容）；`ocr.engines.mineru.{fallback,pending_abort_seconds,max_inflight}` 控制**文档级兜底链与账号串行**（顺位只剩 mineru；pending 超限直接抛 timeout 交下一档，0=关闭止损；`max_inflight` 默认 1 = 同一账号同时只跑一个上传任务）；`ocr.quality_gate.enabled`（默认 true）控制 OCR 质量门——任一引擎输出被 `assess_ocr_quality` 判乱码即转失败走兜底（**纯文本分支全引擎生效**，含 paddle/rapid 主引擎与兜底各层、MinerU 回填页；带图截断检测按 `_TRUNCATION_GATE_ENGINES`（glm/xiaomi/hunyuan）判定；坑点 23，可关）。`ocr.judge`（可选，缺键=关）：`enabled`（默认 false）/ `sample_rate`（0.05）/ `max_blocks_per_book`（20）只由代码读取，本任务未写进 config.yaml；开启后只抽查有 bbox 的逐页 OCR 成功块。MinerU 日额度多处可见（**2026-10-08 起按「份文件」口径，单点常量 `gui.MINERU_DAILY_FILE_CAP=5000`，聚合用 `Database.get_mineru_daily_files`（COUNT 当日 mineru 提交数）**）：GUI 用量页右上角「今日 MinerU：N / 5,000 份」（已用视角）+ 结算页/主界面批次完成面板「MinerU 今日剩余：N / 5,000 份」（剩余视角 `mineru_quota_text(remaining=True)`，2026-08-28 加）+ 运行日志里 run_workflow 开始时的 `[额度]` 行与完成后的资源消耗汇总行（用户口径：写日志+结果页展示即可，不做更多专属 UI）。★旧方法 `get_mineru_daily_pages`（SUM `extra.batch_pages` = 页数）保留但**不再用于额度展示**——它统计的是「这份文件多少页」，不是计费单位，据此展示会与后台严重不符。★`GET /api/v4/quota` 的 `user_left_quota: 0` 是**付费余额**、免费用户恒为 0，**不能用来判断 MinerU 能否使用**。
- **默认输出格式**（gui.py 主界面与重输出面板的 `out_*_var`/`ro_*_var`）：默认勾选 **MD + TXT**（EPUB 生成已于 2026-12-10 下线，勾选框与 `HAS_EPUB_LIB` 一并移除；2026-12-26 起由外部转换器 `python scripts/build_epub.py <md> [--check]` → `output/books/epub/` 承接 MD→EPUB3，仍不在主流程/GUI 内生成）。CLI `--formats` 默认仍是 md。
- **GUI 行为**（`config.yaml` 的 `gui:` 段，gui.py `_load_gui_config` 读取，缺字段用内置默认）：`tray.{enabled, close_to_tray}`（默认开）——关窗=收进托盘后台继续，真正退出走托盘菜单「退出」；`notifications.{enabled, min_interval_seconds}`（默认开，同类 10s 限流）——通知口径见坑点 18。
- **OCR 精度**（`model_cards.json` 卡片 `extra`，GUI 模型配置页工作槽位正下方「OCR 精度」区，**模型通用**——自动作用于当前选中的 OCR 引擎卡片）：`render_dpi`（0/缺失 = 引擎内置默认；>0 显式覆盖，`main._inject_card_precision` 注入引擎实例，`OCREngineRouter.get_recommended_dpi` 优先读它——GLM/Hunyuan/Paddle/Rapid 全部适用）；`image_quality`（90~98，JPEG 质量，默认 95）与 `image_format`（`"png"` = 强制无损，体积约 3~5 倍）——仅对送图引擎 GLM / Hunyuan 生效（本地 Paddle/Rapid 直接读原图，MinerU 上传 PDF 原件，均不适用）。改完下一批次生效；卡片池副标题会显示覆盖摘要（`150 DPI · 无损 PNG`）。区里「自检送图规格」按钮零 API 调用：本机把样张（导入清单第一个文件第 1 页）按「当前设置 vs 引擎默认」各渲染+编码一次，列出像素/送图体积对照——参数生效点（fitz 渲染、PIL 编码）全在本机，对照差异即生效证据；注意混合 PDF 会把 OCR 页 DPI 压到 ≤144、已缓存页不重渲染（须勾「已有结果也重新识别」/「强制走 OCR」）。
- 向后兼容：缺字段不崩（C10 有测试）。

## CLI

```powershell
python main.py --input ./pdfs --output ./output
python main.py --input ./pdfs --output ./output --formats md
python main.py --input ./pdfs --output ./output --formats md,txt
python main.py --input ./pdfs --output ./output --ocr-card auto   # 自动分发（云端主导，默认槽位）
python main.py --input ./pdfs --output ./output --ocr-card paddleocr
python main.py --input ./pdfs --output ./output --file-engines ./output/logs/.engine_map_main.json  # 按书选模型
python main.py --input ./pdfs --output ./output --auto-lanes 4      # 书级并发：4 本分给 4 个引擎同时跑
python main.py --input ./pdfs --output ./output --pause-granularity book  # 书级暂停（GUI 写 .pause_signal）
python main.py --input ./pdfs --output ./output --repair-blank   # 0.98 阈值复判空白页
python gui.py

# 改代码后：一条命令验收（F821 / venv 依赖 / 混合行尾 / pytest 全量）
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify.ps1 -Quick

# 存量成品离线体检（只读，不重跑、不花额度；报告落 output/quality_audit/）
python scripts\audit_books.py --top 20

# 项目健康度体检（只读、默认零网络；--probe 才验 Key，不消耗解析额度）
python scripts\health_report.py

# 成品全文检索（FTS5，本地零网络；首次或加书后先 --reindex）
python scripts\search_books.py 阳明病

# 存量成品从缓存重输出修复（零额度零 LLM；先干跑看计划，再 --apply）
python scripts\reoutput_books.py --dry-run                      # 清洗残留/死链类
python scripts\reoutput_books.py --dry-run --include-error      # 加 error 可恢复书
python scripts\reoutput_books.py --dry-run --include-repeats    # 加重复块书（坑点57修复后）
python scripts\reoutput_books.py --apply --include-repeats      # 真跑（归档目录 output/_custom/archive_reoutput_<stamp>/）
```

HTTP 服务（12-14）：`python server.py` 监听 `127.0.0.1:8003`；`GET /api/health`、`POST /api/jobs`（可选请求头 `Idempotency-Key`）、`GET /api/jobs/{id}`、`GET /api/jobs/{id}/result?index=0`。job 状态在 `output/api_jobs/api_jobs.db`，重启后遗留任务=interrupted 不重跑；错误体 `{detail,error_type}`。

`--formats`：`md`（默认）/ `txt`，任意组合逗号分隔（如 `md,txt`，CLI 已校验非法值）。输出：`output/books/markdown/{name}.md`、`output/books/txt/{name}.txt`（旧布局由 `output_identity.migrate_legacy_layout` 自动迁移）。
`--stages`：`recognize,output`（默认），可只跑 output。`--force` 忽略缓存；`--force-ocr` 强制硬识别（只对文本识别环节有效）。`--stages output --force` = 只重出文档、复用已有识别结果（不传 `--force` 会命中输出缓存直接 skipped，等于空跑）。报告落盘当前由 `GenerateOptions.save_report_path` 控制，CLI 没有 `--save-report` 参数。
`--file-engines`：按书选模型 manifest（见上文「按书选模型」）；不传＝整批同一张卡，行为与旧版一致。`--auto-lanes [N]`：按书把文件分给 N 个不同引擎并行（默认 4，0/不传＝关闭；池来源为 `auto_dispatch.lane_order`，GUI 可勾选/排序；显式 manifest/行级选择仍优先，缺 Key/冷却的卡不进池）。`--pause-granularity`：目前仅 `book`（一本书全部块落库后才停）。GUI 用户清单行级下拉 + 「本批模型」自动生成该 manifest 并追加参数；续跑时 manifest 丢失则回退 `files.ocr_card`。`--auto-lanes` 与 `--file-engines` 同时传：清单里显式指定的书走清单，其余自动分配。

## 坑点表（完整清单移至子文档）

修改 OCR、识别回退、质量门或输出交付前，阅读 [docs/CONTEXT_PITFALLS.md](docs/CONTEXT_PITFALLS.md)。编号保持稳定；主文档仅保留当前架构与索引。

## 回归（scripts/regress_v2.py）

`python scripts/regress_v2.py`（全量 ~14min；`--sample N` 快速验证；`--skip-baseline`）。输出 `output/regression/{md,txt,reports,cache,summary.json}`。第 6 轮（2026-08-17）全达线：epubcheck 108/108、结构 104/108、守恒 108/108、交付 107/108、缓存确定性/no_chapters 防漏/无 LLM 基线全绿（2026-12-10 起 epubcheck 阈值移除，`content_quality.tier` 只做分布统计不设硬线）。4 本结构不可用均为物理极限（章头不在 OCR 文本，质检门拒绝幻觉锚点是正确行为）。

## 数据库约定

SQLite WAL + `threading.RLock()`，所有写操作走 `Database._exec_write`/`_exec`、读操作走 `_query_one`/`_query_all`；改 schema 必须加 `_migrate_tables`。连接用 `cached_statements=0`：跨线程共享时 CPython 语句缓存会偶发读到旧 WAL 快照/`InterfaceError`（2026-12-14 实测），禁止去掉。db 引擎字符串存 `glm`/`paddleocr`/`rapid`/`mineru`/`paddleocr-vl`/`somark`（非卡片 id）。`ocr_judge_scores`（12-03）：Jev 块级抽查一行一块，`add_judge_score` 写、`judge_summary(file_id)` 按书汇总 `{scored, low, mean_prob}`，只增不改、不进 pages 表。API registry 表 `api_jobs` / `api_idempotency` / `api_service_leases`（12-14）：`api_create_job` / `api_get_job` / `api_update_job` / `api_interrupt_stale_jobs` / `api_{acquire,renew,release}_lease` / `api_lease_status`，条件更新按 job_id + lease_generation + 预期 status。

**云端提交账本 `ocr_submissions`**（2026-11-26 建，12-14 修）：一行 = 一次提交，`status` 语义：`unknown`（POST 前预留/无 ID/轮询耗尽；只抑制同家重叠页、不自动解锁）、`submitted`（有远端 ID、可按 ID 取回）、`resolved/lost/cancelled` 终态。方法：`reserve_submission_attempt`（BEGIN IMMEDIATE 原子预留全部页，重叠则整块拒绝）/ `get_unreserved_submission_pages` / `record_submission`（同 key UPSERT，失败返回 False）/ `heartbeat_submission` / `get_recoverable_submissions`（只认 status=submitted 且有 ID）/ `claim_submission` / `finish_submission[_by_key]` / `list_submissions`。**四家云适配器（TeleOCR/MinerU/SoMark/PaddleOCR-VL/Unisound）都在 POST 前经 `_make_submission_sink` 预留并写 unknown**：`ok=False`→`ledger_error` 禁发请求，同家未决页覆盖→整块跳过 `submission_pending`，整块放弃用 `abandon=True` 收口 lost；拿到任务 ID 后同 key 升级 submitted；同步引擎（SoMark `parse_sync`）结果标 `final=True` → 缺页 lost、全页 resolved。`reserve_submission_attempt` 对同 key 续报复用原行（页取并集，原地重试不被自己挡住），换 key 的重叠仍整块拒绝。轮询耗尽保留 unknown，不推断远端未接单。改云端提交/恢复/租约时读，配套 `tests/test_submission_ledger.py` / `tests/test_teleocr_cloud.py`（坑点 76）。

_（2026-09-06 之前的用户待办已全部完成并归档，不再列出；历史见 git log。）_
