# batch_ocr CONTEXT
> 当前状态（2026-11-29 深夜·云知声 u2 异步解析接入，卡在欠费）：**u2-ocr 从「无适配器」变成真适配器**（提交 `e508b2f`/`21b1bca`；前序 `d3d1858`/`b41df15`/`8ba8bc2`/`325a83d`）。① **适配器**：新增 `core/unisound_async_adapter.py`——`POST /v1/files/upload`（`purpose=ocr_async_input`）→ `POST /v1/files/parser/tasks` → 轮询 → 取 `json_file_url`；JSON 是块列表（`page_number` 从 1 起、只覆盖本次上传文件），按「块内 1 基 → 原书页号」映射回填，按 `chunk_pages`（默认 100）导出子集 PDF 分块提交；`model_permission`/`auth_error`/`cancelled` 立即停掉剩余块，`quota_error` 冷却 1800s。② **接线**：`extra_engines` 用 `.env` 的 `U2OCR_API_KEY` 构建 unisound（卡片 `extra.engine` 覆盖 model/base_url）；`engine_lanes` 的 `ADAPTER_CARDS` 增 `u2-ocr`，新增 `ADAPTER_ENGINES`/`card_engine_id`，`card_has_adapter(card_id, card)` 让自建卡靠 `extra.engine` 绑定；`main._create_ocr_router` 把声明 `extra.engine` 的卡注册进 `engine_map`。卡片 `custom_1795848732` 改 `model_id=u2-flash` + `extra.engine=unisound`，槽位仍是 `auto-ocr`。③ **模型 id 事实**：本账号可用 `u2-flash`（建任务 200、轮询即刻 Success），`u2-ocr`/`u2` 返回 `100105 no model … permission`；真实识别仍未成功——建任务现返回 `100104 您的账户已欠费`（HTTP 403，**欠费时上传仍 200**），故页级回填到成品**尚无一次成功样本**，充值后用 `UnisoundAsyncEngine.ocr_document('<真实PDF>', [1,2,3])` 验收。④ **卡片判定与 Key 仍是前置**：`card_has_adapter()`/`primary_card_problem()` 区分 `no_adapter`（硬失败）与 `not_built`（告警后降级）；界面保存的 Key 只进 `.env`（`_scrub_card_keys`/`_card_key_env_name`），`model_cards.json` 的 `sk-` 计数 0。⑤ **处理页**：三块改两栏（处理流程+产出格式 / 并发与重跑），并发区共用一套 grid，分发池摘要同列宽，「本次生效」横到两栏下方，两栏卡片底边齐平。验证：定向 80 passed；全量 pytest **1045 passed / 1 例既有 flaky**（`test_output_identity` 跨进程文件锁 PermissionError，机器空闲时单跑通过，满载时复现）；`verify.ps1 -Quick` VERIFY OK（F821 0、venv 依赖 OK）。详见坑点 82 与 `.trellis/tasks/11-29-u2-ocr-integration/`。
>
> 当前状态（2026-11-29 上一版·DeepSeek-OCR 接入完成且参数/分发池前端可管理）：**已接入生产并提交**（`b8cf0a5`/`b9e5656`）。① `deepseek-ocr` 视觉卡 = 可选主引擎 + 自动分发池第 4 家，复用 `OpenAICompatOCREngine`（engine_id=`deepseek`），prompt `<image>\nFree OCR.`，Key 走 `.env` 的 `SILICONFLOW_EVAL_KEY`（尾号 zvps）；`model_cards.json` 4 处明文 Key（u2-ocr + 3 个 struct 层）已改 `api_key_env` 引用、`sk-` 计数 0，提交阻塞解除。② **前端可管理**：`gui.py` 模型页新增「自动分发（云端主导）」区——显示当前 `lane_order`，弹窗勾选/上下移/改 `max_lanes` 并写回 `config.yaml`（行式改写保注释、写盘前 yaml 自检、无效项标黄且保存前确认移除）；候选池只列 `AUTO_POOL_ORDER` 里有适配器的卡（自建卡写进 lane_order 会静默退回本地 PaddleOCR，故不可勾选）；卡片对话框新增「识别提示词」（真换行 ↔ 字面 `\n`），`build_extra_engines(cards=…)` 让卡片的 model/base_url/prompt/限速覆盖 config 缺省（★界面字段名 `qpm`、适配器参数 `rpm`，`_card_override` 两种键名都认）。③ 改模型/地址/提示词/池时若有批次在跑，明确提示「从下一批生效」（`_ROUTER_CACHE` 在批次启动时构建）。验证：全量 pytest **1023 passed**、`verify.ps1 -Quick` VERIFY OK、真实 Tk 冒烟（按真实 config 渲染 4 家、无异常）；未做真实付费多批并发走查。详见坑点 81 与 `.trellis/tasks/11-28-deepseek-ocr-integration/`。

>
> 当前状态（2026-11-28 硅基流动双 OCR 选型）：**只选 DeepSeek-OCR，PaddleOCR-VL-1.5 放弃**（9 样本/17 次实测）。DeepSeek p50 3.3s / p95 7.3s、正文相似度 0.992、0 复读、走标准 `/chat/completions` 且标记可被现有 `strip_vl_marks` 剥掉；Paddle 5 次 38.6~94.0s（2/5 超 60s，踩坑点 80 读超时红线）+ 目录页 31 次行重复/术语表 2046 个 `✓` 复读故障（后者被 `assess_ocr_quality` 判失败）。**本次只评测未接入生产**（引擎/卡片/配置零改动），接入是独立后续任务。详见坑点 81 与 `.trellis/tasks/11-28-siliconflow-ocr-model-comparison/`。
>
> 当前状态（2026-11-28 模型配置生效性）：**前端填了像没填**有两处真因已修。① 工作槽位下拉原显示卡片 id（`custom_<ts>`），用户改的「显示名称」只写进 `name` 不进下拉——现 `gui.card_display_options` 把显示名与 id 分离：`slot_vars`/`slots.ocr`/`--ocr-card` 仍存 id（契约不变），下拉显示 name，重名追加 ` [id]`。② 结构层 LLM 后端链路一直真实（`pipeline` → `load_struct_layers` → `LLMCascade`），但 **outline 缓存 key 原只含文件路径+页内容，不含模型配置** → 换模型后重输出命中旧缓存、零调用；现 `providers.struct_signature`（base_url/model/temperature/reasoning_effort/max_tokens + 层顺序，**绝不含 api_key/name**）入 `compute_cache_key` 第三参，旧 560 份缓存自然失效。`llm` stage 事件与 report 增 `structure_source`(cache/llm/none) / `active_models`（脱敏），GUI 结构分析行与批次汇总显示生效层。终点审查发现并修复：卡片池刷新会重建映射 dict，事件回调原捕获初始对象导致新增卡片选中静默失效——现统一走 `gui.slot_id_for_label` 运行时查表。验证：全量 pytest **1010+ passed**、`verify.ps1 -Quick` VERIFY OK；未做真实付费 LLM 调用与人工 GUI 走查。提交 `c608067`/`c815475`/`acdd852`/`4bad95d`/`bec8fce`/`e0d83fa`；本地 `config.yaml`/`model_cards.json`（含明文 Key）未 stage 未提交。详见 `.trellis/tasks/archive/2026-11/11-28-model-config-wiring/` 与 spec §8。
>
> 当前状态（2026-11-28 历史导出与按钮整理）：**历史页工具栏新增「导出 CSV」**：按当前搜索/状态筛选导出全部命中行（不受 50 行/页限制），列含书名/来源绝对路径/产出文件（ownership 索引解析，缺失留空）/识别/生成状态/页数/批次/时间/完整失败原因，UTF-8 BOM + CRLF；纯函数 `gui.history_read_export_rows`/`history_export_row`/`history_export_csv_text` + `_history_where` 单一筛选出口，只读 DB 不建表；主界面拆为「产出格式」与「并发与重跑」，导入区「跳过库里已完成的书（开始前）」（开始前挑书），重跑区「重新跑：不用缓存」（`--force`）与「强制 OCR」（`--force-ocr`），「清空清单」只在用户清单标题行一处、导入栏改「清空导入」；两个开关语义未变。验证：全量 pytest **991 passed**（新增 11 例）、`verify.ps1 -Quick` VERIFY OK、真实 Tk mainloop 导出 587 行 + 完成回调正常；未做用户人工 GUI 走查。提交 `e0a4ef7`/`fcb55ba`/`670e102`；本机 `config.yaml`/`model_cards.json` 含明文 Key 的改动未 stage 未提交。上一版（11-27 台账化）：**历史页从「12 条批次级 JSON」改成「每本书一行的可检索台账」**。① 主数据源 = `output/batch_ocr.db` 的 `files` 表（实测 585 本：done 413 / error 170 / pending 2；项目根 `batch_ocr.db` 是 0 行空壳，**不可做数据源或验收**）；旧的 `.gui_history.json` 不删不改，只在「旧批次」筛选下作只读展示。② `gui.py` 新增模块级纯函数 `history_stage_states` / `history_row_from_file` / `history_filter` / `history_page` / `history_legacy_rows` / `history_output_info` 与只读查询 `history_read_ledger` / `history_read_logs`（`mode=ro` URI，同 `completed_db_paths`；**不实例化 `Database`、不 DDL、不 join `usage_calls`**）。③ 历史页 8 列（书名/来源目录/识别/生成/页数/批次/时间/失败摘要）+ 搜索（250ms 防抖）+ 状态筛选（全部/完成/失败/待处理/旧批次）+ 50/页分页 + 详情面板（完整来源路径、ownership 索引产出格式、logs 最近 20 条）+ 只读三件套（打开输出目录/复制来源路径/看日志）；**不做重输出/重新处理行内按钮**，四态（无历史/筛选空/加载中/读失败）显式呈现。④ 输出目录按 `books/{markdown,txt,epub}/{stem}.{ext}` 真实布局定位（索引 `formats` 是**嵌套 dict**：`{stem, formats:{md:{sha256...}}}`；旧扁平格式兼容）。配套 `tests/test_history_ledger.py` 27 例（临时库夹具，不碰真实库）。验证：全量 pytest **980 passed**（1 例 `test_output_identity` 既有 Windows 文件锁 flaky，单跑通过，与本任务无关）、定向 70 passed、真实 Tk 窗口交互冒烟（筛选失败=170/585、翻页越界钳制 4/4、详情与 20 条日志、旧批次 12/12）、真实库只读验收（585 本）、`codegraph` 复核无重复实现；**未做**用户人工 GUI 走查（AC9，需真实窗口里筛选+行内动作）。任务 `11-27-history-ledger`，详见 `.trellis/tasks/11-27-history-ledger/`。
>
> 当前状态（2026-11-26 最新·3 家云动态取书 + 硅基流动下线）：**「自动分发」重新变成真的并行**。① `AUTO_POOL_ORDER` 与 `auto_dispatch.lane_order` = `mineru-ocr → xf-ocr → modelbest-ocr`（质量优先），`max_lanes` 4；**siliconflow 整条下线**（60s 读超时 → 冷却 → 熔断，接到的书被甩给本地逐页兜底；引擎/卡片/配置/lane/测试全移除，`RETIRED_CARDS` 兜住旧配置）。② 新增 `AutoBookQueue` + `main.run_auto_lanes`：每条 lane 一次一本，**跑完一本领下一本**（不再开跑前分死）；逐页云**优先**领 ≤300 页的书，队列只剩大书时兜底领一本（`AUTO_LANE_PAGE_CAP` 只是优先线）；行级手选的书仍固定给对应卡片；引擎冷却/熔断时**不领书、已领的放回队列**。③ 两家逐页云（xf / modelbest）接入 `account_gate`，`ocr_image` 的 POST 全程占位，容量 = 界面「同时上传」（`--cloud-inflight`，默认 2；1 = 严格一收一出）；`_CLOUD_INFLIGHT` 做成进程级。④ 界面口径：「同时跑几本书」= lane 条数（`--auto-lanes = min(同时跑, 可用引擎数)`），「同时上传」= 每家云在飞任务数；进度区新增「并行 N 本：书名 页进度 · 引擎」。⑤ 同目录重复启动已堵：GUI 起子进程前抢 `launch_guard`，main.py 判重前移到 import 阶段（重复的 1 秒内 exit 2）。验证：全量 pytest **946 passed**；GUI 面板冒烟；`verify.ps1 -Quick` VERIFY OK；未调用真实 OCR 服务、未上传文档、未读 `.security/`。
>
> 当前状态（2026-11-26 上一版·账号串行 + 并发去黑话 + PaddleOCR 云下线）：**「并发调了没用」按根因重做**。① **PaddleOCR 云（paddle-cloud）整条下线**——AI Studio 当日 43 个作业仅 4 成功、服务端随机 500（`Client-Platform` 头实测无相关性），客户端把 `state=failed` 当终局、一次失败丢整块 100 页；引擎/卡片/自动分发候选/lane 映射/配额展示/配置/测试全部移除，云端文档级只剩 MinerU，本地 `paddleocr`（中层 PP-OCRv5）不动。② **新增 `core/account_gate.py`**（按「引擎+账号」的进程级信号量，容量 = `ocr.engines.mineru.max_inflight`，默认 1），包住**提交→轮询→下载**全程，所有书/块/线程共用；块并发取 `min(max_concurrent, max_inflight, 块数)`，默认**严格串行**（前一个任务返回落盘后才发下一个上传）。这才是「会不会同时传多个文件」的唯一决定项，见坑点 77。③ **新增 `--cloud-inflight`**；GUI 并发区重做：场景预设（最稳/快一点/只跑本地/自定义）+ 三个与命令行一一对应的旋钮 + 固定一行「本次生效」，文档级主引擎时「单页并发」置灰并写出强制值；删掉对云端完全无效的「预渲染上限」。行级下拉首项改「跟随本批 · <本批模型>」并随本批模型即时刷新。④ **内置卡可删**：删除后写入 `model_cards.json` 的 `removed_builtins`，下次启动不再自动补回（内置只当首次安装模板），最后一张卡有拦截。验证：全量 pytest **934 passed**；GUI 面板冒烟（构造界面 + 预设联动 + 命令行含 `--cloud-inflight`/无 `--max-inflight` + `removed_builtins` 不补回）；未调用真实 OCR 服务、未上传文档、未读 `.security/`。
>

> 当前状态（2026-11-26 收尾·P1 提交账本 + 租约/心跳）：**云端提交先落库，重跑先取结果再决定重传**——新表 `ocr_submissions`（`core/database.py`，含 `idempotency_key` 唯一 + `owner/lease_until`）。写入点不是「调用返回后」，而是客户端 `_begin_submission`（**发建任务请求之前**）经 sink 回调落库，故进程被强杀也留得下「远端可能有任务」；拿到任务 ID 后 UPSERT 补 ID（`record_submission` 幂等，已收口状态不回退，`billing_units` 取最大）。返回后 `_finalize_submission_records` 按真实结果收口：本块页全部返回→`resolved`；有 ID 无结果→保持 `submitted`（下轮先取）；无 ID 且确定性失败→`lost`；取消→`cancelled`。识别前新增 **2.4 步** `_recover_cloud_submissions`：按 `engine` 找能 `recover_document_submission` 的引擎（含 auto 卡内候选），**只轮询下载不重传**（`MinerUClient/PaddleOCRClient.fetch_submission`，恢复轮询上限 300s，避免用 1200s 把启动钉住），写页后 `resolved`；拿不到按 `poll_attempts<3` 挂账，否则 `lost`。并发保护：`claim_submission` 租约（900s）+ 两个 client 在 60s 心跳点 `heartbeat_submission` 刷新 `last_polled_at/lease_until`，进程被杀后租约自然过期才由下次接手。`auto` 编排层经 `set_submission_sink` 转发给候选引擎。限制：账本按 `engine_id` 找引擎，配置里摘掉该引擎时旧账记 `lost`；恢复只补页，不提供「取消远端任务」能力（远端可能仍在跑并计费）。验证：新增 `tests/test_submission_ledger.py` 22 例；定向 OCR 回归 224 passed；全量 pytest **955 passed**（6 条既有 DeprecationWarning）；`verify.ps1 -Quick` VERIFY OK；未调用真实 OCR 服务、未上传文档、未读 `.security/`。
>
> 当前状态（2026-11-26 深夜·S 级小修）：**提交/取消边界补四道缝**——① **提交尝试位**：`mineru_api` / `paddleocr_api` 在发出建任务请求**之前**就计一次 `submit_attempts_this_call`，适配器改判 `submitted = 有任务 ID 或 尝试数 > 0`。起因：响应丢包/读超时时云端可能已建出任务并扣额度，旧代码只看「是否拿到 batch_id/job_id」→ 判成没提交 → 又把整本传第二家（双倍计费），这是上一轮 `58e676b` 没堵住的同类窗口。② **取消判据统一**：新增 `main._is_cancelled`，同时认顶层 `error_type` 前缀与逐页 `errors` 里的 `cancelled:`；两个云端 client 都把用户取消降级成逐页 errors（`errors[pn] = "cancelled: …"`），顶层恒空，而旧代码只用**精确相等**比顶层 → 取消被当成「结果未知」（不换云端是对的，但本书会继续逐页识别、最后记 `done` 而不是 `skipped`）。`_doc_degrade_reason` / `_document_result_uncertain` 与 2.5/2.6/2.7 的 5 处判断已全部改走它。③ **部分成功可见**：已提交云端但剩余页 ≥ `ocr.document_fallback_min_pages` 时写 WARN「不再换第二家文档云，缺口页交本地逐页链」——此前是静默换挡，用户只感到变慢（同 2026-10-10 方剂学那类）。④ **`pytest.ini` 加 `testpaths=tests`**：根目录 `pytest` 原会连带收集 `vendor/scripts/test_page.py`（argparse 在收集期抛 FileNotFoundError）报 3 个 collection error，于是「全量」只在显式 `pytest tests` 时成立。验证：全量 pytest **933 passed**（新增 10 例：补交尝试位 4 例、取消判据 6 例）；定向 OCR 回归 159 passed；`scripts\verify.ps1 -Quick` VERIFY OK；未调用真实 OCR 服务、未上传文档、未读 `.security/`。

> 当前状态（2026-11-26 晚·止损）：**书级分派池收回文档级云端，提交/取消边界已收敛**——`AUTO_POOL_ORDER` 与 `ocr.engines.auto_dispatch.lane_order` 都只剩 `paddle-cloud → mineru-ocr`。起因：池里带 xf-ocr / siliconflow / xiaomi 时，4 本书分给 4 家，两家逐页云端的请求发出后服务端不回包（py-spy：线程停在 `SSLSocket.read`），40 分钟零产出；即便正常，一本千页书按逐页 2~3s/页也要 45 分钟，而文档级云 0.87s/页只要 15 分钟。逐页兜底仍由 `fallback_order`（xiaomi→paddleocr→rapid）在每条 lane 内接管，不进书级选型。配套：逐页云端单页超时 180s→60s（`xf_ocr_adapter` / `openai_compat_ocr` / `modelbest_ocr` 的默认值，config `request_timeout` 可覆盖），让熔断（5 次失败）在 5 分钟级生效而不是 15 分钟级；`document_order` 把 paddle-cloud 放回第一顺位（5xx 已归 `server_error` 触发冷却，见 39fb060）。本轮新增：云端已提交即禁止外围文档级换家；部分结果的缺页只走本地逐页链；取消停止当前文件后续识别并标记 `skipped`，远端任务状态仍可能未知。验证：全量 pytest **922 passed**；`scriptserify.ps1 -Quick` VERIFY OK；未调用真实 OCR 服务、未读取 `.security/`。
>
> 当前状态（2026-11-26 更晚）：**书级自动分发并发 + 单独取消某一本**——① `--auto-lanes [N]`（`nargs="?"`，const=4，0/不传=关闭）：不写 manifest 也能把书分给 N 个不同引擎**同时跑**（并发单位是书，不是页）。池 `AUTO_POOL_ORDER`（**只文档级**：paddle-cloud → mineru-ocr；2026-11-26 晚收回逐页卡，理由见上方最新状态与坑点 74），`ready_auto_pool` 先剔缺 Key 的云卡（本地卡恒可用；映射表 `_AUTO_CARD_KEY_ENV`）；`assign_books_to_engines` 按页数降序、以「页数 × 引擎速度权重」贪心均衡（大书给快引擎），每条 lane 内也按页数降序先啃大的。分配结果**不写** `files.ocr_card`（下次重跑要能重新均衡；用户手选只走 manifest 行级覆盖）。GUI：槽位/「本批模型」选 auto 卡时自动追加 `--auto-lanes`，条数读 `ocr.auto_dispatch.max_lanes`（默认 4，0/1=关）。② **单独取消某一本**：`.skip_signal` 内容升级为 `{"files":[绝对路径...]}` 精确名单；main 用 `_TLS.file`（thread-local）回答「本线程当前哪本书」，引擎的无参 `cancel_check` 也能命中；`_consume_cancel` 只移除当前这本并加 `_CANCEL_LOCK`（两条 lane 同时取消不同书不会互相覆盖名单）；旧空/时间戳信号改为**一次性令牌**（先删到文件的 lane 才跳），否则 4 条 lane 会一次跳 4 本。GUI 清单行尾：批次内的行显示停止图标 → 只取消这一本；队列行仍是「× 从清单删除」。限制：已提交云端的文档块不打断（当前块跑完、下一块提交前才停），费用照计。验证：`tests/test_engine_lanes.py` 28 passed；全量 pytest **902 passed**；端到端冒烟（单 lane 顺序 4 本、取消最后一本）→ 只有 1 行 `[SKIP] book_d.pdf`，其余 3 本照跑。未验证：真实云端 4 lane 并发（消耗额度）、GUI 人工点击走查。③ **保守降级**（同轮追加）：文档级主引擎整本 0 产出、或剩余页 ≥ `ocr.document_fallback_min_pages`（默认 50，0=关闭）时，先换下一家文档级云端（`_try_document_chain`），不再直接掉本地逐页（Paddle 375 页全 500 → xiaomi 逐页 17 分钟）；本次已试引擎记入 `_tried_doc` 传给 `_rescue_with_document_fallback(skip_ids=...)`，避免同一家上传两遍。自动分发候选顺序改由 `ocr.engines.auto_dispatch.lane_order` 配置（已临时摘掉 paddle-cloud），`document_order` 同步只留 mineru-ocr；Paddle 块并发改由 `ocr.engines.paddle_cloud.max_inflight_jobs` / `window_mode` 配置（默认 2/barrier，可设 1 串行）。全量 pytest **905 passed**（新增：整本失败换文档级、skip_ids 不重复试）。已知限制：取消信号依赖 thread-local，文档引擎的块级子线程里 `_skip_requested()` 取不到当前书（只能整本在书边界取消）；自动分配不写 `files.ocr_card`，GUI 批次面板看不到实际分配（只有日志）。
>
> 当前状态（2026-11-26）：**自动分发引擎（auto-ocr）**——新增 `core/auto_dispatch.py`：一个**编排层引擎**（不是某家引擎的 auto 模式），选它之后不再逐本选模型。书级分派 `paddle-cloud → mineru`（按页 20k/天、无 pending 卡死史在前；按份 5k + 整夜 pending 史在后），**只有 0 产出才换下一家**（部分成功换人 = 整本重传第二家、双倍计费），`cancelled` 不换人，全失败返回空 pages 交本地逐页链。声明 `document_level=True` + `per_page_supported=False`：逐页仍走 `xiaomi→paddleocr→rapid`，质量门/熔断/记账全部复用，不另立一套。`model_cards.json` 新增 `auto-ocr` 卡并设为 `slots.ocr` 默认；`--ocr-card auto` 可用。**口径修正**（复核发现）：`_document_ocr_pages` / `run_workflow` 原先按 `engine.engine_id` 判计费与切块，auto 会把 Paddle 的按页讲成 MinerU 按份、100 页/块讲成 190；现读 `active_engine_id` / `billing` / `chunk_pages`（代理首选后端），日志/事件/状态行用 `res["engine"]`，并顺手修掉「paddle-cloud 走文档级时日志与 `ocr_degraded` 写死 mineru」。验证：全量 pytest **890 passed**；`verify.ps1` VERIFY OK。未验证：真实云端批次端到端、GUI 人工走查（槽位显示 / 行级下拉 / 预览文案）。 提交止损（2026-11-26）：Paddle/MinerU 已接单却无结果时返回 `submitted_result_unknown`，禁止自动/外围文档级链换供应商；任务 ID 进降级记录供排查，但强杀后的持久恢复/同任务重轮询尚未实现（坑点 75）。
>
> 当前状态（2026-11-25 收尾）：**页完整性校验（漏页 / 归位 / 去标记）**——新增 `core/page_integrity.py`（只读纯函数，配套 `tests/test_page_integrity.py`）：① **漏页**：pages 必须覆盖 1..total_pages，缺行/越界/重复/乱序都报；缺行不改变成品指纹，所以输出前校验放在缓存判断**之前**，否则缺页书永远无人发现。② **归位**：本次识别成功（`expected_done`）的页必须在库里落成对应 page_num 的 done，否则报「未写回」。③ **去标记**：done 页残留的 `ocr_failed`/`pdf_render_failed` 等失败标记由识别收尾自动清空（`fallback=…` 是降级说明，保留），成品「⚠️ 识别失败」块随状态归位自动消失。接入：`run_recognize` 收尾（`[完整性]` 日志 + stats.integrity）、`_run_output_target` 输出前预检、GUI `_reoutput_one` 漏页护栏。验证：全量 pytest **859 passed**；`verify.ps1 -Quick` VERIFY OK。未验证：真实批次端到端。
>
> 当前状态（2026-11-25 更晚）：**多批次并行落地（云引擎进程级隔离）**——① **批次维度**：`files.batch_id` + `idx_files_batch`（`Database._migrate_tables`），`set_file_batch/list_batches/get_batch_summary`；`main.py --batch-id`（落库 + 独立日志 `output/logs/batch_ocr_<slug>.log`）、`--primary`（覆盖 slots.ocr，仅本进程）、`--list-batches [--json]`。② **新云引擎**：`core/openai_compat_ocr.py`（OpenAI 兼容逐页，进程内按 engine_id 共享 RPM 令牌桶）、`core/modelbest_ocr.py`（`/v1/document-parse`，逐页 Markdown）、`core/extra_engines.build_extra_engines` 由 `_create_ocr_router` 并入 engine_map；缺 Key 返回空 dict 不抛。③ **GUI 批次页签**（**默认隐藏**：`gui.ENABLE_BATCH_TAB=False`，界面与旧版完全一致——不注册页签、主批次不加 `--batch-id`、日志仍写共用 `batch_ocr.log`；代码全量保留，改 True 即恢复）（`_build_batch_tab`/`_start_batch`/`_run_batch_task`/`_tick_batch_panel`）：一行一批（清单/引擎/页进度/状态/停止），`gui.batches.max_concurrent`（默认 4）超限排队、批次结束自动放行；停止只杀本批；主批次也登记一行（带 `--batch-id`），自动续跑沿用同一 id；退出遍历全部批次 `kill + taskkill /F /T`。④ 同输出目录并行：**只有本 GUI 同目录已有批次在跑**才补 `--allow-concurrent`，单独一批仍保留互斥体保护（外部进程在跑时照旧拒绝）。另加两道防灾难闸（GUI 内层）：**同一云引擎不允许两批并发**（`_batch_engine_conflict`，本地引擎按 `ocr.fallback_order` 判定可共用）、**同输出目录下清单有交集直接拦截**（`_batch_input_overlap`，防同一本书被两个进程重复上传/重复计费）；批次进度用 **read-only sqlite3 URI** 读（`_read_batch_summary`，不走 `Database.__init__` 的 DDL，避免对正在写的库做迁移/建索引）。验证：全量 pytest **828 passed**；`verify.ps1 -Quick` OK；GUI 无头自检（登记/进度聚合/排队与跳过/引擎冲突/清单重叠/只读读库不建库/日志前缀）。**未验证**：真机同时跑两批的端到端（单批停止、日志不串、退出无残留需人工确认）。
>
> 当前状态（2026-11-25 深夜）：**兜底链 v3 重构（坑点 71，用户要求"MinerU 后排、每个云引擎都重排"）**——① **顺序反转**：`ocr_router.ocr_image` 删除「配了 document_fallback 就主引擎一失败即 defer」的早退，改为**本地链全败才上云**；熔断打开时也只跳过主引擎、本地链照常接管。② **文档级兜底链多档**：`document_fallback` 从单槽位（硬编码 MinerU）改为有序列表 `[paddle-cloud, mineru]`，`_rescue_with_document_fallback` 逐档 try、救回页立即剔除；落库引擎名取 `res["engine"]`（不再写死 mineru）。③ **pending 硬止损**：`pending_abort_seconds`（mineru 300s / paddle-cloud 600s）连续拿不到 running/首页进度即抛 `timeout` 交下一档——旧行为干等满 1200/1800s，实测两批 pending 12+ 分钟后进程消失、两本书永久 processing。④ **审核拒不再当引擎故障**：讯飞 400 的 `10040/10014`（响应体含"根据相关法律法规/不予显示"）归 `sensitive_content`，不计熔断、不重试。⑤ 日志：逐页进度行与云端救援行加 `[书名]` 前缀。验证：全量 pytest **813 passed**（改写 4 条旧语义用例 + 新增 2 条链路顺序用例）；`verify.ps1 -Quick` F821/依赖通过，仅剩既存的 `single_instance.py` 混合行尾（非本次改动）。**未验证**：真实批次端到端（需重启 GUI 后跑一本有失败页的书，看「本地链未救回 N 页 → 交文档级兜底 paddle-cloud」日志与 pending 5 分钟放弃行为）。
>
> 当前状态（2026-11-25 晚）：**讯飞 xf-ocr 可用性修复 + 三处静默/熔断缺陷（坑点 70）**——① `core/xf_ocr_adapter.strip_vl_marks()` 剥掉 PaddleOCR-VL 方言的 `<|LOC_nnn|>` 定位标记（实测 p267 16185 字符里 1376 个标记，剥后 1057 字、质量门由「复读失败」翻正为合格；p269 剥后仍复读，属真幻觉、拦截正确）；`empty_result`/全标记输出不再进 30s 冷却（避免与熔断叠加）。② **质量门失败不再计入基础设施熔断**：`low_quality` 单列 `_CircuitState.quality_fails` + `circuit_breaker.quality_failure_limit`（默认 20 次），成功页清零；半开试探拿到坏页只按基础冷却重开、不翻倍——此前 xf-ocr 15 秒 10 次质量门就熔断两次、正常页全被拖死。③ 逐页链新增进度心跳（每 20 页或 60 秒一行「已处理 N/M 页 / 失败数 / 当前引擎 / 已用分钟」）——此前 235 页静默跑近 1 小时、日志零输出，外部看与卡死无法区分。验证：全量 pytest **807 passed**（+4 例）；实网两页对照（p267 合格 / p269 拦截）；`MinerU _poll_batch` 心跳（坑点 68④）代码已在但**还没在新进程里跑过整本**，下次整本云端解析时以「解析中 state=… 已等 N 分钟」日志为准。**随后扩到全引擎审计（同页实跑 4 引擎 + 全库扫描）**：paddle-cloud 的 `<img src>` 图片标签与 `<html><body>` 文档壳同类修复（`_rewrite_html_images` + R4 补 html/body），全量 **810 passed**。**xiaomi 质量结论（10 页对照 + 3237 页历史）**：正文错字少于 rapid（髂/髌/胫 vs 骼/髋/腔）、保留英文术语与标题层级、表格页输出规范 markdown 表格、无标记泄漏无复读；弱项是图内标注不识别（p40/p100）与拓扑示意图跳读（p160：只出正文 96 字，图内标签串本就不该进正文）。
>
> 当前状态（2026-11-25 下午）：**批次稳定性 4 项（10 批次/12% 推进事故复盘落地，坑点 61/68）**——① **续跑口径改正**：`parse_pdf` 本就只导出/上传 `page_nums` 里的页，旧文案「本次仍整本上传…计 1 份额度」是错的；现提示「只上传未完成的 N 页（已识别 X/Y 页跳过）；按 190 页/块计约 K 份额度（单块超 200MB 会二分）」，`_status` 的 scan 由「整本上传解析中」改为「上传未完成页解析中」，批次预览/结算报告的额度口径统一为「按提交文件（块）计费——190 页/块，每块 1 份」（实测 966 页=6 份、244 页=2 份）。② **上传心跳**：`core/mineru_api._ProgressFile` 包住上传文件对象，每 30s 或传完打一行「MinerU 上传中 <file>: N%（a/bMB，Ns，xMB/s）」；保留 `__len__`（Content-Length）与 `__iter__`（判断流式 body），否则会退化成表单上传。③ **同输出目录批次互斥**：`core/single_instance.batch_mutex_name(output_dir)` 按目录 hash 命名互斥体 + `is_busy()` 只探测不持有（GUI 用；直接 `is_first_instance` 会让 GUI 自己占锁挡住子进程）；`main.py` 在 `setup_logging` 后检查，默认 `sys.exit(2)` 并打印中文原因，`--allow-concurrent` 可显式放行；`gui.py` 拉起子进程前探测，命中则弹窗 + `_finish("已取消")`。④ **跨路径同名重复提示**：`core/database.find_done_same_name()` + `run_workflow` 在扫描后打印「[重复] N 本同名书在库里已有成品（路径不同）」，仅 `recognize` 阶段执行，只提示不跳过、异常不阻断批次（背景：14 组同名不同路径、22 本已有成品仍排进批次）。验证：全量 pytest **766 passed**；冒烟：同输出目录起第二个批次打印「[X] 已取消」并 exit 2，`--allow-concurrent` 放行（随后因输入路径不存在 exit 1）。另同日落地 **GUI Key 池管理**：模型配置 → MinerU 卡片「编辑」里可直接增删/上下移/掩码查看池内 Key（`gui.normalize_key_pool` 去重保序），保存只写 `.env`（`MINERU_API_KEYS` + 单 Key 变量同步首位），卡片 `api_key` 恒为空、卡片行显示「API Key 池 N 把」；全量 pytest 至此 **773 passed**。**当晚（MinerU 整夜 pending）另接入两个云端替补（坑点 69）**：PaddleOCR 云（文档级，100 页 87s≈0.87s/页，单文件 ≤100 页、20,000 页/天，卡片写「· 20,000 页/天」）与讯飞 MaaS 逐页 OCR（纯文本、无图，**限免至 2026-12-31 10:00**，卡片写「· 限免至 12-31」）；GUI 卡片新增 `note` 备注行，状态行/续跑提示/批次预览全部按引擎取口径；端到端实跑 3 页成功（3 张图落盘）；随后额度统计扩到三家（份/页/页），全量 **803 passed**。
>
> 当前状态（2026-11-25 上午）：**看门狗撤回 + Key 池收口**——批次看门狗属个人临时工具，**已从仓库移除**（`scripts/cloud_watchdog.py`、`tests/test_cloud_watchdog.py` 删除；README/CONTEXT/事故文档不再把它当项目设施）；保留并修常态代码：坏 key 真正进 `_dead_keys`（修 2 把 key 持续 401 时轮换递归到 RecursionError）、`_poll_batch` 每轮重算 Authorization（换 key 后不再对着旧 key 空转）、key 状态加并发锁；GUI 改 MinerU Key 时同步写 `MINERU_API_KEYS` 首位，"已配置"判定也认池。验证：全量 pytest **760 passed**。
>
> 当前状态（2026-11-18）：**项目健康度自检 + 批次可预期性补全**（需求规格 `.codeartsdoer/specs/quality_upgrade/spec.md` 按实测收窄为 v2：复检/错字密度/封面提示词冻结，依据见该文档 §0.1）——新增 `scripts/health_report.py`：只读、默认零网络、报告脱敏，六组检查覆盖双解释器依赖、Key 有无（**只判存在，绝不回显**）、配置死键（坑点 36 的三条报「警告+已知无作用」不报失败）、引擎资产/字体、GPU、状态库/成品计数；`--probe` 只打 MinerU `GET /api/v4/quota` 与结构层 `GET /models` 两个不耗解析额度的鉴权端点（本机实测 20 通过/3 警告/0 失败，三条警告正是 circuit_breaker / document_fallback_wait / mineru.fallback 三个死键）。批次预览补两项：`main.history_sec_per_page` 取 `usage_runs` 近 20 次成功批次的秒/页中位数（无样本回落 6.0s/页、读库失败不阻断），`degrade_books` 按清单顺序算「几本额度不够、整本降级本地链」；`format_batch_preview` 一次说清「要几份 / 够不够 / 多久」。结构层 GUI 说明由「LLM 通读正文」改为「前 40 页筛出的证据」（实际不送全书）。同日继续落地：`core/quality_scan.py`（判据与 audit 同源，交付侧只写 report、不改判）、`core/generation/metadata.py`（前 5 页抽作者/出版社/年份，`OUTPUT_RULES_VERSION` 4→5）、`core/prompts.py`+`prompts/`（两组 v1，加载失败降级并由体检报错）、`scripts/prompt_eval.py`（快照 diff，不做效果评估）、`scripts/search_books.py`（FTS5，385 本/8 万段）、`docs/RESTORE.md`（换机恢复）；体检补 **epubcheck** 项（缺 jar=失败——交付线此时会静默跳过校验）。GUI 入口同日补齐：工具栏「项目体检」「全书检索」；`start()` 后台 `_preview_batch` 打「要几份 / 够不够 / 多久」；`book_done` 事件增 `quality_tier`，结算页与结果面板累计显示「内容质量：良好/一般/建议复核」（**不进 delivery_verdict**）。
>
> 当前状态（2026-11-10）：**存量成品修复批次 + assemble 双切 bug 根因修复**（承接 11-04 体检 123 本需复核的盘点）——四个逻辑单元：`84d22ff` reconcile 收口陈旧 pending（13 本卡「剩余」不可重试 → 标 interrupted 可重试）+ 全库 processed_pages 校正（坑点 55）；`3900069` audit 报告 DB 只读富化（源文件缺失标注 + 未完成书清单：41 本未完成、36 本源缺失）；`a5ac555`+`68727d2` 新增 `scripts/reoutput_books.py` 从缓存重输出修复（60 本实跑 0 失败，html_table 残留 56→10 本，配套 14 例；旧副本可恢复归档到 `_custom/archive_reoutput_*`）+ scanner 体积过滤可见化 / files.index O(n²) / 文本层 _status 节流；`66ee5a1` **assemble 末章未在附录起点收口 → 附录内容在成品里出现两次**（50 本「重复块」书的真根因，实测针灸治疗学 404 块、守恒 1.4424，而交付线只查守恒下限放它 pass）——末章收口到 appendix_pi + 守恒上限门 1.10 + 分子剥 ⚠ 块对齐分母口径（坑点 57）。修复后重复书重输出已完成第二轮 9 本（`--include-repeats`；中西医结合内科学 27→0、恶的透明性 5→0、重读马克思 14→1，另 4 本重复仍在——抽查坐实是合集多册重复前言/版权页/作者简介，属内容本身，非装配 bug）。验证：全量 pytest 661 passed；assemble 35 例（含附录只切一次/上限门/1.01 不误伤）；reoutput 实跑 60 本 0 失败。详见坑点 55/56/57；`11-10` 体检判据再修两条：① 教材模板行块（`【…】`/`一、`/`1.`）整块相同不算重复（中西医结合内科学 98 处假 review）；② 整块过半是纯符号行/≤3 字碎片同样跳过（谢林著作集 56 处全是 6 个 `•`）——全量体检 364 本 review 59→28，仅重复类 9→7（坑点 58）。
>

> 当前状态（2026-11-04）：**EPUB 自动封面 v2 并入生产**（风格 demo 逐轮拍板后落地，视觉基准 `_jobs/cover_demo/out/`）——`core/generation/cover.py` 整文件升 v2：三套程序化版式（A 古籍竖排 / B 现代大字 / C 分栏式）按 `sha256(书名) % 3` 分配（同书永远同一张），8 组高对比深底配色按 `sha256(书名|palette) % 8` 取（近白墨 #f9f5ea + 亮金，对比度 ≥8:1；纸面墨色 #241f18）；底行统一「约 N 万字 · 全 M 章」（缺项只显另一项，都缺显「电子书」），**删掉 v1 的「OCR 精校 · 全 N 章」顶栏与 batch_ocr 注脚、不盖印章**（用户明示「精校」名不副实）。竖排「、」排「·」、末列孤字 ceil 均分（7+1→4+4）；横排 152px 起档 + 描边伪粗 + GaussianBlur 10 暗色光晕。字体走 `output/assets/fonts/LXGWWenKai-Regular.ttf`（霞鹜文楷，无 Bold 用 stroke_width 伪粗）→ STKAITI/simkai/msyh 兜底。新增可选 D AI 插画（SenseNova `sensenova-u1.5-lite` 1024×1536 b64_json，Key 只存 .env，`BATCH_OCR_COVER_AI=0` 可整体关）：背景按 `sha1(title|author)` 缓存在 `<covers>/bg/`，`timeout=(10,90)` 不重试，底部 210px 纯实色带 + 3px 金线压死免费档「日日新」水印；无 Key/超时/坏图一律安静回落程序化。`COVER_VERSION=2` 让 v1 缓存自然失效，缓存摘要含 chapters/words_wan。验证：全量 pytest **603 passed**；真机实渲染 6 本真实书名（三模板全覆盖）+ 2 本走真实接口（水印区被信息带完全遮住）+ 真管线出书 epubcheck 0 错 0 警。详见坑点 53。
>

> 当前状态（2026-10-10）：**MinerU 云作主引擎后的第二批实跑修复**（承接次日凌晨那批，四个逻辑单元 `378b892`/`305d7e9`/`2725417`/`303b8ac`）——① **云端输出可读性**：MinerU 返回**规整 HTML 表格**，而出版清洗 R4 只去标签不留结构 → 整表被拍扁成一行数千字；正文还混着 `images/<hash>.jpg` 裸路径与 `complex_table`/`simple_table` 占位标记。新增清洗 **R3.5（`html_table_to_markdown`，必须先于 R4）**，rowspan 向下重复、colspan 留空占位；裸路径正则由排除式改**路径安全字符类**（原写法会把粘在路径后的 `<table><tr><td>` 一并吞掉，表格结构全毁）；入库前 `_strip_mineru_marks` 与清洗层**共用同一份正则**，缓存重输出即可修存量数据（坑点 37）。② **EPUB 表格 thead 被重复包裹** → epubcheck 288 条 RSC-005；markdown 库已产出规范 `<thead>/<tbody>`，`_table_thead` 又包一层。修后 0 错 0 警（坑点 38）。③ **大文件上传写超时**：354MB 的书二分后两半各 ~180MB，固定 `(30,600)` 超时下必然白传、且在同一预签名链接原地重试 3 次 → 整块判死、160 页全退本地慢链。改**体积自适应超时（120~1800s）+ 流式发送 + 失败即二分重切**（坑点 39）。④ **降级可见 + 额度即账**：新增 `[EVENT] ocr_degraded`（永久错误弹「需要你处理」、整本 0 成功弹单本降级提醒）、`云端解析` 状态行与 30/60/120/240s 稀疏心跳；云端调用返回后**立即** `_flush_ocr_usage`（此前缓冲到整本收尾，进程中断即丢账）（坑点 40）。验证：全量 `pytest` **492 passed**；**语料级 EPUB 复核**（`status=done` 且源文件在磁盘的书全部重输出 md/txt/epub）epubcheck 全绿，清洗后 `images/` 残留、表格占位标记、裸 HTML 标签**三清零**；`docs/batch_ocr-architecture.html` 已按当前架构重生成（补 Xiaomi-OCR-0、修悬空的 glm 边界引用、四绿交付线）。实跑还揪出并修掉第 5 个问题：**CLI 收尾 `NameError: mineru_pages`**——用 MinerU 跑完整本后打印资源报告即崩（10-08 改额度口径时漏改 markdown 报告出口，只测了 DB 聚合所以没暴露），已修并补 `UsageSummaryReportTests`（坑点 41）；两本卡在 `processing` 的大书（820 254MB / 824 360MB）用新上传逻辑跑通，820 已 112/112 页补齐。实跑另揪出两个坑：**本地引擎的表格方言乱码**——Xiaomi-OCR-0 兜底接手的页整页是 `<fcel>/<lcel>/<nl>` 扁平标记，R12 转义后落成 `&lt;fcel&gt;` 印进成品（新增 R3.6 统一转 markdown 表格，坑点 42）；以及**输出缓存不认规则变更**——表格清洗修好后重输出直接报「已跳过」，磁盘上还是旧乱码成品，现把 `OUTPUT_RULES_VERSION` 并入指纹（坑点 43）。再往前一层排查（全库 175683 页 + 真机诊断）又抓出四个问题：**复读机页**（整页同一句话几十遍，字符全合法所以既有质量门一条都不拦）新增 `is_repetition_loop`（坑点 44）；**MinerU 空表块被拼成假正文**——`_walk_text` 递归取值把 `image_source`/`table_type`/侧栏标签拼成 4~19 字正文，低于质量门判定长度，187 页的表格内容就这么静默丢了（同时回答了「为什么 25~30% 页回落本地」：云端对解析不出的整页表格返回空表块；并堵住 v2 位置页码少一页就整体错位的洞）（坑点 45）；**图片从未交付过**——引擎只留图注丢图、清洗层无条件删图片语法、交付层没有图片目录，三层各丢一次，现打通为「引擎落 `![](images/<sha>)` + 内容寻址共享库 `<out>/assets/images/` → 清洗保留自有引用只删残留死链 → MD 随附 `markdown/images/`、EPUB 内嵌 `OEBPS/Images/` 并逐个进 manifest」，引用收口按文件是否存在两侧同删（实网单页验证 + 交付链 epubcheck 0 错 0 警）（坑点 46/47）。
>
> 前次状态（2026-10-08 晚）：**架构转为「云端优先、本地兜底」**——`slots.ocr=mineru-ocr`，MinerU 云（文档级）作主引擎，**额度打满后失败页自动回落 `xiaomi-ocr → paddleocr → rapid-ocr` 本地链**（用户拍板）。同日三处优化：① **PaddleOCR 改懒启动**——`_warmup_local_engines` 只预热当主引擎的 paddle，worker 冷启动 8~82s 而它全历史仅 366 页，兜底位不再每批白付；真兜到时由 `ensure_ready()` 按需冷启。② **删混元权重** `vendor/models/hunyuan-ocr-1.5/`（实占 **3.7GB**，含 GGUF + 完整 HF 原始权重/dflash，比原记录 1.25GB 大得多）。③ **MinerU 额度口径更正（重要）**——计费单位是**文件份数不是页**：后台显示「今日解析文件数 / **5000**」，提交一次任务扣 1 份、与页数无关（实测 8 页书扣 1 份，20.6s 全部成功）。原代码按 `SUM(extra.batch_pages)` 聚合并写死「1000 页」，与后台完全对不上；已新增 `Database.get_mineru_daily_files`（COUNT 提交数）+ 单点常量 `gui.MINERU_DAILY_FILE_CAP=5000`，GUI/CLI 展示全部改按份数。**★另注：`GET /api/v4/quota` 返回的 `user_left_quota: 0` 是付费余额，免费用户恒为 0，不能用它判断 MinerU 能否使用**（曾据此误判为不可用）。
> 前次状态（2026-10-08）：**GLM-OCR 因额度耗尽彻底退役**，主引擎切本地 Xiaomi-OCR-0。删 `core/glm_ocr_adapter.py` + `tools/hyocr15_bench/glm_compare.py`、`model_cards.json` 摘 `glm-ocr` 卡、`config.yaml` 摘 `ocr.engines.glm`、`_DEFAULT_FALLBACK_ORDER` 改 `xiaomi-ocr → paddleocr → rapid-ocr`，main/gui 全链摘除；**附带修复**：质量门截断检测原先只对 GLM 生效，改为按 `OCREngineRouter._TRUNCATION_GATE_ENGINES`（glm/xiaomi/hunyuan）判定——小米同样把 confidence 写死 0.95、无词级明细，GLM 下线后这层防护本会跟着消失。router 的 `glm_engine` 构造参数与 `glm_error` 兼容别名**保留**（公共契约 + 历史记账行解读）。计划与依据见 `docs/xiaomi_ocr0_feasibility.md` §5.1 Phase 2。

> 前次状态（2026-10-07）：质量审计的四项后续缺陷均已修复：跨批次/GUI 输出归属与正文/成品摘要缓存校验、Xiaomi 截断响应拒绝及失败记账、线程镜像共享账本/文件上下文/熔断与半开单探针、本地兜底按需冷启动和推理串行。保留此前短 PDF 标题兜底、`--repair-blank` 修复及识别后输出缓存失效修复。证据、提交和验证边界见 `docs/quality-audit-2026-10-07.md`。

> 最近核对：2026-09-30（**Xiaomi-OCR-0 接入完成 + 资产收拢 + 链重排**：新增 `core/xiaomi_ocr_adapter.py` 取代 hunyuan-ocr；`_DEFAULT_FALLBACK_ORDER` 改为 `glm-ocr → xiaomi-ocr → paddleocr → rapid-ocr`；router 的 `hunyuan_engine` 泛化为 `local_server_engines` 列表（兼容别名保留）；**GUI 6 处按 `hunyuan-ocr` 硬编码改为数据驱动**（`_is_local_server_card` 按 `extra.local_server`）；**所有模型/运行时资产收进项目 `vendor/`**（7.4GB，.gitignore 排除，不再散落 `D:\tmp`）；`model_cards.json` 3 处 API Key 明文全部移入 `.env`（`api_key_env`，**其中 2 处已在 git 历史中，建议轮换**）。验证：全量 `pytest` **356 passed**；`scripts/smoke_xiaomi_engine.py` 端到端 PASS（primary=xiaomi，fallbacks=[glm,paddleocr,rapid]，单页 14.84s 含冷启动）。**GLM-OCR 未退役（现行使用中）**）；2026-09-30（**Xiaomi-OCR-0 Phase 0 完成**：外来模型已引入并验证——权重 1.66GB 落 `D:\tmp\xiaomiocr0\weights\`，自转 GGUF **Q8_0 795MB** + mmproj 197.7MB（转换+量化 44 秒），**现有 llama.cpp b10712 二进制直接可用**（转换脚本需 llama.cpp master，已克隆到 `D:\tmp\xiaomiocr0\llamacpp-src`）；实测单页：冷 4.37s / 热 2.72s、144.9 tok/s、显存仅 **+1.43GB**（hunyuan 为 2.1GB），输出质量优于 hunyuan（全角标点、原生圈码 ①②③，无需 `_normalize_circled` 修 LaTeX 残渣）。**代码尚未接入**——等用户给节点。详见 `docs/xiaomi_ocr0_feasibility.md` §0.5）；2026-09-30（**CUDA 环境固化**：实测确认本应用 `hunyuan-ocr` 引擎确实跑在 CUDA 上——生产同参启动 llama-server 后显存 1724→3999 MiB（+2.2GB）、进程出现在 nvidia-smi 计算进程表、实载 `nvcuda.dll`/`ggml-cuda.dll`/`cublas64_12.dll`；CUDA 源头 = `D:\tmp\hyocr15\llamacpp\rt\`（llama.cpp cu12.4 自带 CUDA 12 运行时，**本机无系统 CUDA Toolkit/nvcc**，属正常）；新增 `docs/CUDA_ENV.md`（环境地图 + 装新模型决策树 + 坑点）与 `scripts/cuda_report.ps1`（一键体检）。**重大坑点：`hunyuan_server.log` 里搜 `CUDA`/`offload`/`load_tensors` 全 0 命中，但 GPU 确实在用**——该 llama.cpp 构建不打印 device/load_tensors 行，**日志不能用来判断是否上了 GPU**，判据只能用显存增量或进程模块表；另发现 `D:\path` 的 `onnxruntime-gpu` 已被 CPU 包覆盖（`get_available_providers()` 只剩 CPU/Azure），RapidOCR 的 CUDA EP 当前是断的）；2026-09-18（两条排查：① 结构层「连接不上」= GUI 测试按钮 max_tokens=8 + 不透传 reasoning_effort 的正文恒空误报，另 hunyuan 送图漏 numpy 分支致 invalid_image——见坑点 29；② EPUB 整章降级为纯文本的根因=OCR 残留未闭合 HTML 标签 + 渲染层「一失败就整章降级」过粗暴，已补清洗 R12/R13 并加标签平衡抢救（全量 244 本降级清零），同时输出默认改为 MD+TXT——见坑点 30，GUI 默认格式见「配置」）；2026-09-16（UI 图标体系：全界面 emoji/字符符号换成 Segoe Fluent Icons 线性图标——页签/分区标题/按钮/状态/图例/结算页/日志内联字形，新增 core/ui_icons.py，见坑点 28；同日早先：模型配置页新增「OCR 精度」通用区：卡片级渲染 DPI 覆盖 + 送图编码质量/无损 PNG，模型通用、下一批次生效；卡片编辑对话框不再重建 extra 抹掉精度键）；2026-09-06（hy 卡「拉起服务」手动拉起按钮 + 卡片顺序提前 paddle，44fef1a；用户待办五项 GUI 人工走查确认全清）；2026-09-05（backlog 假成品+prompt 膨胀批次：硬交付线第三门→第四门（识别完整性）/ run_output+GUI 重输出空壳拒写 / evidence 候选行跳过目录页去重——针灸学中药学候选末页 18/21→43）；2026-09-05（管线优化批次：MinerU 多块并行 max_concurrent / 标题定位归一化行缓存 / assess_ocr_quality Counter / GUI 缓存重输出一次 generate）；2026-09-05（09-05 错误排查批次：日志带日期戳 / MinerU 成功写文件日志 / GLM 读超时不内部重试 / 半截 PDF 三防线落地 / fallback_order 键名归一化——坑点 27）；2026-08-28（GUI 批次完成效果改版：结算页快照化+完成记录入口 / 左右分栏结果面板 / MinerU 剩余行）；2026-08-27 两批优化（OCR 侧质量门推广全引擎 / MinerU 页质检 / 永久错误不重试；生成侧渲染前置过滤 / 降级缓存 TTL / 质检门换层重试——详见管线段与坑点 23/24；同日修复 MinerU 日额度聚合无参调用全废——坑点 25）

## 一分钟速览

批量 PDF/图片 OCR → Markdown / EPUB / TXT。正式流程：`recognize` + `output`。

```text
输入 -> scanner -> Database
              -> OCREngineRouter（主引擎 → 本地逐页链 xiaomi→paddle→rapid → 云端文档级 mineru）
              -> run_output -> core/generation/pipeline（六阶段）
              -> output/{markdown,epub,txt}/{name}.{md,epub,txt}
```

GUI 关窗收进系统托盘（后台继续），退出走托盘菜单「退出」（强杀全部子进程树）；桌面通知只发必须人工处理的事件（见坑点 18）。批处理干净完成后：导入栏自动清空（有失败/跳过则保留）、弹「批次完成」结算页（重新处理 / 一键重试未成功 / 打开输出目录，见坑点 21）；结算内容定格为 `settlement_snapshot` 快照，操作按钮行「完成记录」可随时重开（弹窗被关掉/挡住也不丢）；主界面「批次完成效果」区左=用户清单、右=批次完成结果（计数/交付判定/需复核明细/未成功/MinerU 剩余额度，实时刷新）；用户清单每行显示实时页级进度、头部计数按已完成/失败/跳过/剩余分开统计。窗口收托盘期间跑完的批次也会先恢复主窗口再弹结算页（2026-08-24 改，原收托盘不弹窗）。

## 引擎档位（v2 现状）

| 档位 | 引擎 | 默认 | 说明 |
|---|---|---|---|
| **编排层（默认）** | **自动分发（auto-ocr 卡）** | **是** | 不绑定具体引擎：按书在云端文档级之间分派（**2026-11-26 起只剩 MinerU**），**只有 0 产出才换下一家**（部分成功换人 = 整本双倍计费）；逐页兜底仍走本地链。选它就不用逐本选模型；单本要指定引擎时在行级下拉覆盖 |
| 文档级兜底（唯一） | **MinerU 云（mineru-ocr 卡）** | 是（可当主引擎） | mineru.net v4 API，整 PDF 上传按页回填 md；**免费 5000 份文件/天（★按文件计费，不是按页）**；单文件 ≤200MB、≤200 页。pending 时会把整条流水线钉在同步阻塞上（实测两批 pending 12+ 分钟、进程消失），故有 300s 硬放弃。作主引擎时仍不自我兜底（`document_fallback=None`），失败页走本地链。**PaddleOCR 云（paddle-cloud）已于 2026-11-26 下线**：AI Studio 当日 43 个作业仅 4 成功、服务端随机 500，客户端一次失败丢整块 100 页 |
| 高·本地 | Xiaomi-OCR-0（xiaomi-ocr 卡） | 兜底首选 | llama.cpp Q8_0，**资产在项目内 `vendor/`**（`vendor/llamacpp/` + `vendor/models/xiaomi-ocr-0/`），免 Key；服务端 `--image-min-tokens 1024`；llama-server 跟随宿主进程退出（零孤儿），批次开始预热（`ocr.engines.xiaomi.preheat` 可关）；GUI 卡片显示服务真实状态 + 「拉起服务」按钮（**数据驱动：`_is_local_server_card` 按 `extra.local_server` 判定**）。实测冷 4.4s / 热 2.7s 每页、显存 +1.43GB、输出全角标点+原生圈码；**Real5 抗干扰榜 95.24 第 1**（TeleOCR 该项无数据）、OmniDocBench 96.83、Wild 87.94。**MinerU 额度打满后的第一道接住者** |
| **中** | **PaddleOCR 经典** | 是 | 常驻 worker；非 VL；输出 MD。**2026-10-08 改懒启动**：worker 冷启动实测 8~82s，而它全历史仅处理 366 页；`_warmup_local_engines` 现**只预热当主引擎的 paddle**，兜底位不再白付启动开销（真兜到时由 `ensure_ready()` 按需冷启动） |
| 低 | RapidOCR | 兜底 | 进程内 ONNX，快 |
| 退役 | 本地 MinerU / PaddleOCR-VL / VLM-OCR / **HunyuanOCR-1.5** / **GLM-OCR** | — | **GLM-OCR 于 2026-10-08 因额度耗尽彻底卸载**：适配器 + 卡片 + 全链接线已删（git 可回溯），router 的 `glm_engine` 参数与 `glm_error` 别名保留供历史记账行解读。**HunyuanOCR-1.5 于 2026-10-08 连权重一并删除**（`vendor/models/hunyuan-ocr-1.5/`，**实占 3.7GB**——含 GGUF 与完整 HF 原始权重/dflash 子模型，比先前记录的 1.25GB 大得多）；它 09-30 即被 Xiaomi-OCR-0 取代、全历史仅处理 1 页、Real5 90.32 显著低于小米 95.24，回滚价值已尽。适配器文件 `core/hunyuan_ocr_adapter.py` 与其测试保留 |

**兜底链 v3（2026-11-25 重构，用户要求 MinerU 后排）**：`主引擎 → 本地逐页链 → 云端文档级链 → error`。

① **本地逐页链** `xiaomi-ocr → paddleocr → rapid-ocr`（`ocr.engines.fallback_order` 可配，短键名自动归一化见坑点 27；文档级引擎不进此链）。**主引擎任何单页失败都先走这条链**——包括熔断打开时：熔断只跳过主引擎，不再像旧逻辑那样直接 defer 给云端（旧行为让 7 页小缺口白等 20 分钟云端队列）。
② **本地链全败** → router 返回 `document_fallback_needed` + `local_chain_failed=True`（main 据此不再逐页重试同一串引擎；瞬时错误例外，保留重试预算）→ `run_recognize` 收尾按 `ocr.document_fallbacks` **有序列表**（2026-11-26 起只剩 mineru）整批救援；每档独立 try，救回的页立即从集合剔除，不重复上传。
③ **云端仍救不回** → 再走一次 `ocr_fallback_only` 本地链（最后保险）→ 仍失败标 error（诚实口径，不静默）。
**主引擎本身是文档级**（MinerU 作主）时不挂文档级兜底（避免整本重传第二家、双倍计费），失败页走本地逐页链。

**选 auto-ocr（自动分发）时**：主引擎是编排层（`document_level=True`），它自己按顺序调云端文档级引擎、**只有 0 产出才换下一家**；因此 `document_fallbacks` 恒为空（再挂一条链等于重复提交第二家）。云端没返回的页照旧走本地 `xiaomi→paddleocr→rapid`，落库引擎名取 `res["engine"]`（真实引擎，不是 `auto`）。

**错误语义统一（三层，别混）**：
- **页面属性**：`sensitive_content`（内容审核拦截，含讯飞 400 的 code 10040/10014）、`low_quality`（复读/乱码）、`empty_result` → **不计引擎熔断、不重试**，直接换下一个引擎。
- **瞬时故障**：`network_error`/`server_error`/`rate_limited`/`timeout`/`endpoint_error` → 计冷却/熔断，保留逐页重试预算。
- **永久错误**：`missing_api_key`/`auth_error`/`quota_error` → 逐页引擎立即断出交兜底；文档级引擎走自身冷却（quota 锁到次日零点）。

**质量门**：任意引擎返回文本但明显乱码（替换符/控制符/单字符占比>60%/冷僻符号>15%，`assess_ocr_quality`）→ 视同单页失败，主/兜底各层全引擎生效；「整页复读同一句话」也归这道门（`is_repetition_loop`，坑点 44）；带图截断检测按 `OCREngineRouter._TRUNCATION_GATE_ENGINES`（`{glm, xiaomi, hunyuan}`）判定，paddle/rapid 有词级 confidence 故不做。

**主引擎不健康**（available=False 或熔断）→ **轮询等恢复**（每 2s 查 `primary_ok`，恢复即提前继续；上限 `ocr.document_fallback_wait_seconds` 默认 120s）→ 仍不可用才整本切云端，且只对**文档级主引擎**生效。熔断参数 `ocr.circuit_breaker`：默认 5 次 / 30s 起步，反复熔断冷却翻倍 30→60→120…封顶 300s，成功归零。

## 云端文档级引擎策略（MinerU，2026-11-26）

**止损铁律（2026-11-25 事故后固化，已进代码不再只写文档）**：
- **pending 硬放弃**：`mineru.pending_abort_seconds` 默认 300s。连续拿不到 running/首页进度就直接抛 `timeout` 交下一档——排队不会因多等而变快。旧行为是干等满 `task_timeout`（1200s），实测两批 pending 12+ 分钟后进程直接消失。
- **只接本地链的漏**：文档级引擎不再接"主引擎一失败"的页，只有本地 `xiaomi→paddle→rapid` 全败才轮到云端。
- **账号级串行（2026-11-26）**：`core/account_gate.py` 按「引擎+账号」建进程级信号量，容量 = 界面「同时上传」（`--cloud-inflight`，默认 2；1 = 严格一收一出）。一个任务「上传→等结果→下载落盘」全程占位；所有书/所有块/所有线程共用同一把闸。MinerU 与两家逐页云（xf / modelbest）都已接入——这才是「会不会同时传多个文件」的唯一决定项（详见坑点 77）。
- **3 家云书级并行（2026-11-26）**：`ocr.engines.auto_dispatch.lane_order` 默认 `mineru-ocr → xf-ocr → modelbest-ocr`（硅基流动已下线，见坑点 80）；选 auto-ocr 且池内 ≥2 家时走 `main.run_auto_lanes`，每条 lane 一次一本、跑完一本领下一本（`AutoBookQueue`），>300 页的书**优先**给文档级云、只剩大书时逐页 lane 兜底领。界面「同时跑几本书」= lane 条数（`--auto-lanes`），「同时上传」= 每家云在飞任务数。
- **MinerU 补漏只吃漏页额度**：fitz `doc.select` 只把漏页抽成临时 PDF 上传，漏 5 页花 5 页额度。

```text
一本书 → 检出需 OCR 的页（PDF 文本层页跳过，不浪费额度）
     → 按 190 页/份切块（API 单文件 ≤200 页上限，留余量）
     → 每块 = 1 次任务提交 = 扣 1 份额度（★按文件计费，与该块页数无关）
     → MinerU 返回每页 md，成功页直接落库
     → 失败页留在 pnums → 走逐页链 xiaomi-ocr → paddleocr → rapid-ocr
```

- **官方限流策略（2026-11-24 记录自 mineru.net 接口页）**：
  - 提交任务接口（单文件创建解析任务 / 文件批量上传解析 / urls 批量上传解析**共用一个频控**）：**50 个文件/分钟**。
  - 单个用户一天最多上传 **5000 个文件**，其中 **html 文件最多 100 个**。
  - 获取任务结果（单任务 / 批量结果**共用一个频控**）：**1000 次/分钟**。
  - 官方保留「根据系统负载动态调整限流策略」的权利；**超出限制的请求将被系统拒绝**。
  - 对照本项目实际用量：workers=1 一本一本处理，每本按 190 页/份切块，**2026-11-26 起账号闸门默认容量 1（同一账号同时只跑一个任务）** → 提交峰值**远低于 50 份/分钟**（442 本批次全天只提交 41 份）；轮询侧 _poll_batch 2s→10s 退避、单账号同时 1 个任务 → **远低于 1000 次/分钟**；本项目只喂 PDF/图片，**不涉 html**，不受 100 个/天约束。客户端自查日额度在 config.yaml 的 ocr.engines.mineru.daily_file_cap（5000，按提交份数计）。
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
- **降级必须可见、额度必须贴消费处落账**（10-10 第二批修复，坑点 40）：`[EVENT] ocr_degraded`（带 `permanent`，GUI 分流「需要你处理」/单本降级提醒；**只报永久错误与整本 0 成功两种**，掉几页但其余成功的正常情况不打扰）、`stage="云端解析"` 状态行 + 30/60/120/240s 稀疏心跳（写明「静默属正常」）、云端调用返回后**立即** `_flush_ocr_usage`（引擎 `take_usage` 排空，路由再 drain 不重复计数）。



`pipeline.generate(output_dir, filename, pages, GenerateOptions, progress_cb) -> {md, txt, epub, report}` 是唯一入口（main.py `run_output` / GUI 缓存重输出 `_reoutput_one` / `save_markdown_output` / `save_txt_output` / `save_epub_output` / `save_epub_from_text|file` 全部走它——重输出多格式选中时**只 generate 一次**，md/txt/epub 从单次结果落盘；2026-09-05 优化，原逐格式各跑一次整管线）。

```
db 页记录
 → ① collect     _collect_page_blocks（沿用）+ 完整性预检（pending/error 计数）
 → ② page_polish 逐页选优（ocr_md_text > words重排 > ocr_text）+ 内容 hash（缓存 key）
 → ③ evidence    前40页宽松捞候选（宁滥勿缺，LLM 甄别；目录页候选跳过不与 toc_text 重复）
 → ④ llm_structure 查缓存 output/structure_cache/{hash}.json → miss 则多层 LLM cascade
                   → 严格 JSON → 【确定性质检门】→ 不过门带反馈重试 ≤2 → 仍不过降级
 → ⑤ assemble    锚点切章（校验与切章共用 match_title_in_pages）+ 字数守恒 ≥95%
 → ⑥ render      clean_publish_markdown 唯一出出口（R3.5 云端 HTML 表格 / R3.6 本地 <fcel> 方言 → markdown 表格）
                  → 图片收口 resolve_own_image_refs：缺文件的引用两侧同删（MD 不留死链 / EPUB 不留 RSC-007）
                  → MD(TOC) + TXT(纯文本) + EPUB3 → epubcheck 0错0警
                  → 【硬交付线】四绿=pass 成品；不达标标「需复核」
```

- **结构模式**（report.structure_mode）：`llm`（质检门过）/ `no_chapters`（合法性核查过）/ `glm_headings`（降级，GLM ## 标题切）/ `single_chapter`（无任何结构，标「需复核」）。
- **兜底链（永远出书）**：LLM 全败 → GLM 页标题切章 → 整本一章；识别未完成页 → 「⚠️ 识别失败（页 N）」引用块 + 事件 `recognition_incomplete`。
- **缓存**：outline 缓存 key = `sha256(file_path + 每页(page_num, content_hash))`——re-OCR 后自动失效，纯重输出命中（二次零 LLM 调用，C2 有回归锁）。**降级结果也缓存**（2026-08-27）：条目带 degraded/degradation/gate_forced 字段，`polish.DEGRADED_CACHE_TTL_SEC`(6h) 内复用零 LLM、过期当 miss 给恢复后的 LLM 重试，正常条目永久有效（`outline_cache_usable` 单点判定；tests/generation/test_degraded_cache.py 锁三态）。
- **成品归属**（10-07）：CLI/GUI 共用 `core.output_identity.output_target`，来源规范化路径持久分配书名；占名时追加稳定摘要后缀。同来源生成与元数据写入受 OS 文件锁保护；EPUB 先暂存、选中格式全产出才发布。`output/.output-ownership/index.json` 记录来源、页指纹和各格式 SHA-256；output=done、指纹与成品均匹配才缓存。无归属旧成品保留，首次重生成另取名。索引损坏显式失败。
- **report dict** 不默认落盘，质量信息走前端日志（GUI `[EVENT]` 协议 + 标红）；CLI `--save-report` 可选落盘。

- **操作纪律（11-24 事故后固化）**：① **失败即停手**——云端解析卡住超过 12 分钟就切本地链（xiaomi-ocr），不再往云端塞新任务；官方**没有取消端点**（DELETE 实测 405/404），超时的僵尸任务只能等服务端回收，堆积会形成正反馈。② **探针按需 + 预算**——平时零云端请求，只在判定卡住时探 1 次，两次间隔 ≥30 分钟、每天 ≤6 次；固定频率探测在服务端拥堵时是净负担。③ **切换按人工执行**——批次看门狗是**个人临时脚本，不纳入项目**（2026-11-25 从仓库移除）；需切链时手工重启批次（DB 里已识别页不重复花额度）。④ **判卡住只看批次日志**（最后一条「MinerU 云端解析开始」之后没有完成标记），不看 DB 的 processing 行（跨批次陈旧状态会误报）。⑤ **归因三步**：同一 key 成功过 ⇒ key 没问题；换 key 同为 pending ⇒ 服务端；再考虑账号 / 配额 / 网络。详见坑点 59/60/61 与 docs/mineru_incident_2026-11-24.md。
- **实测吞吐（11-25 云端恢复后）**：1090 页 8 分钟（切 6 块）、2578 页约 4 分钟、385 页 2 分 52 秒（178/179 页成功）→ 约 120~160 页/分钟；剩余 411 本约 20~25 小时。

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
- **书名归一**（`core/generation/title.py`）：`resolve_book_title(filename, llm_title)` 定书内显示书名——① 结构恢复 ④ 的 LLM 本就要求输出 `book_title`（此前被丢弃，现透传并随 outline 缓存持久化，零额外调用）；② 规则清洗去下载站/格式/ISBN/编号/副本序号噪音，保留「第X版」「卷（2）」；③ 原名兜底，绝不出空书名。校验：LLM 书名须过 `is_sane_title`，且**丢了版本信息**（清洗版包含它）时不采信。只影响 dc:title/封面/md·txt 兜底标题/`report["book_title"]`，**输出文件名与 book id 仍按源文件名**（归属稳定）。
- **封面**（`core/generation/cover.py` + pipeline `_resolve_cover`）：定档=显式 `cover_path` > 源文件同名图（`书.pdf`→`书.jpg/.png`，**不认泛化 `cover.*`**，避免同目录多书串封面）> 按书名自动生成 > 无。自动封面 1200×1800 JPEG q90：**三套版式按 `sha256(书名)%3` 分配**（A 古籍竖排 / B 现代大字 / C 分栏式，同书永远同一张）、8 组高对比深底配色按 `sha256(书名|palette)%8` 取、底行统一「约 N 万字 · 全 M 章」（缺项只显另一项，都缺显「电子书」）、竖排「、」排「·」+ 末列孤字 ceil 均分、横排 152px 起档 + 描边伪粗 + 暗色光晕；**全图不出现「精校」、不盖印章、不加 batch_ocr 注脚**。可选 D：存在 `SENSENOVA_API_KEY` 时用 SenseNova `sensenova-u1.5-lite` 生成 AI 背景（`BATCH_OCR_COVER_AI=0` 关），背景按 `sha1(title|author)` 缓存在 `<covers>/bg/`，**底部 210px 实色信息带压掉免费档水印**，失败/超时安静回落程序化。缓存于 `<output>/assets/covers/`（内容寻址，摘要含 chapters/words_wan；版式改动 +1 `COVER_VERSION`）。无 CJK 字体/渲染异常一律返回 None（`BATCH_OCR_COVER_FONT(_BOLD)` 可指定），绝不连坐出书；`EpubOptions.auto_cover=False` 可关。报告记 `report["cover"]={mode,path}`（mode 仍只 `explicit|source_file|generated|none`）。

### output 目录布局（产物根 = CLI/GUI 的 `--output`）

- 成品：`books/markdown/{name}.md`（同目录 `images/` 是它引用的图片副本，移走即缺图）、`books/epub/{name}.epub`（含自动封面）、`books/txt/{name}.txt`；旧布局 `{markdown,epub,txt}/` 首次调用 `output_target()` 时自动迁移（同名不覆盖）
- 资产：`assets/images`（内容哈希共享库，md/epub 的图源）、`assets/covers`（自动封面缓存）
- 状态：`batch_ocr.db`(+wal/shm，GUI/CLI 共用，**动之前先退出程序**)、`structure_cache/`(LLM 大纲缓存)、`usage/`(用量记账)、`.output-ownership/`(归属索引 + 每源一个 lock，锁靠 msvcrt 字节锁、占位文件可清)
- 人工：`_custom/`（`校对版/` `纯净版/` `cleaned/` 手工整理稿）、`quality_audit/`（审计留档，docs 引用）
- 可删：`__pycache__`、`.output-ownership/*.lock` 中 ≥7 天未动的；禁删：`markdown/images`（md 的图）、`assets/images`（导出源）、`batch_ocr.db`
- 根目录 `_README.txt` 是同一份口径的本地副本（`output/` 被 .gitignore，不进 Git）

## 关键文件

| 文件 | 作用（何时读） |
|---|---|
| `core/generation/pipeline.py` | 六阶段编排 + GenerateOptions + 报告契约（改输出流程时读） |
| `core/generation/providers.py` | LLMLayer/LLMCascade 多层 LLM 级联 + load_struct_layers（配结构层/层降级逻辑） |
| `core/generation/llm_structure.py` | recover_structure + quality_gate + match_title_in_pages（结构恢复/质检门）；定位器带 `pb["_norm_lines"]` 行归一化懒缓存——质检门逐条目与切章逐锚点共用同一批页块，每行只归一化一次（2026-09-05） |
| `core/generation/evidence.py` | 前40页证据收集 + is_toc_page_loose（导入自 text_utils） |
| `core/generation/assemble.py` | 锚点切章 + 守恒 + delivery_verdict（硬交付线） |
| `core/generation/polish.py` | 逐页规整 + outline 缓存（compute_cache_key/load/save） |
| `core/generation/render.py` | render_markdown + render_txt + pack_epub + epubcheck 硬验收（render_txt 直出纯文本，不经 TOC/锚点）。pack_epub 内嵌图片到 OEBPS/Images 并逐个写 manifest、章内引用改写 `../Images/`；**images_dir 必须显式传入**（交付在 staging 临时目录里渲染，靠 output_dir 推路径必然落空，坑点 47） |
| `core/generation/cover.py` | 自动封面 generate_cover/find_sibling_cover（v2：三模板 + 8 配色 + 底行字数章数 + AI 背景与降级；折行禁则/孤字救援/字体链/缓存；改封面样式、字体、AI 增强或排查「为什么没封面」时读） |
| `core/generation/title.py` | 书名归一 clean_book_title/is_sane_title/resolve_book_title（改书名清洗规则、LLM 书名采信口径、排查「书名还是脏的」时读） |
| `core/text_utils.py` | words_to_markdown / clean_publish_markdown（**R1-R13 唯一清洗出口**；R3.5 `html_table_to_markdown`、R3.6 `xiaomi_table_to_markdown`、R3.5b/c 云端裸路径与占位标记）；**公式定界与保护**（2026-11-29，坑点 86）：入口 `delimit_bare_latex`（`\(..\)`/`\[..\]` 归一、裸残片包 `$`、清 `latex` 标记）→ `hold_math_spans`/`release_math_spans` 占位隔离（`\ue000N\ue001`），R10 的 `_strip_latex_residue` 只处理区间外；改清洗规则/公式消失/公式被包错时读；**自有图片引用**（`images/<sha>`，坑点 46）：R3 先摘引用占位再放回、`own_image_names`/`rewrite_own_image_refs`/`resolve_own_image_refs`（按资产目录收口，MD 与 EPUB 共用一份口径）/ inject_heading_anchors_and_toc / strip_markdown（TXT 去语法，纯文本输出专用）/ is_toc_page_loose / _merge_cross_page_paragraphs（旧结构规则已删） |
| `core/output_manager.py` | save_markdown_output + _collect_page_blocks（页面收集不变量） |
| `core/page_integrity.py` | **页完整性校验单一出口**（2026-11-25）：`check_page_integrity` 只读检测漏页（缺行/越界/重复/乱序）、未归位（本次成功页没落成 done）、假成功（done 空正文）、残留失败标记（done 仍挂 ocr_failed）；main 识别收尾自动清标记并告警、输出前预检与 GUI 重输出护栏共用。改「漏页判定」「去标记」时读，配套 `tests/test_page_integrity.py` |
| `core/account_gate.py` | **账号级上传闸门**（2026-11-26）：按「引擎+账号」的进程级 `BoundedSemaphore`，容量默认 1 = 同一账号任意时刻只有一个任务在飞（提交→轮询→下载全程占位，同线程可重入）。排查「为什么还在同时上传多个文件」「串行上传失效」时第一个读这里；配套 `tests/test_mineru_api.py::AccountGateTests/AccountSerializationTests`、坑点 77 |
| `core/engine_lanes.py` | **文档级上传窗口 / 书级暂停 / lane 基元**（2026-11-26）：`DocumentWindow(account)` 提供 `book()` 书级独占与 `map()` 块级 barrier/sliding 并发（块并发被 `account_gate` 的在飞上限封顶、书原子）；`PauseController` 管 `.pause_signal` 书边界暂停；`OutputPool` 出书解耦；`read_engine_manifest/resolve_card_for/group_files_by_card` 支撑按书选模型。改上传并发、暂停语义、按书选模型时读，配套 `tests/test_engine_lanes.py` |
| `core/auto_dispatch.py` + `main.py` | 自动云端分派、已提交任务状态和识别回退（改自动分发/云端重试时读；提交账本写入/收口/2.4 恢复：`_make_submission_sink` / `_finalize_submission_records` / `_recover_cloud_submissions`；坑点 75/76） |
| `docs/CONTEXT_PITFALLS.md` | OCR 路由、云端提交、质量门和生成/交付的历史问题与回归约束（改这些路径前读） |
| `core/output_identity.py` | OutputTarget/output_target：CLI/GUI 成品归属、命名、锁、暂存发布及指纹缓存（改同名输出、缓存/并发生成/重输出时读）。**改清洗/渲染规则必须 +1 `OUTPUT_RULES_VERSION`**（进指纹，否则规则修了已有书重输出仍报「已跳过」，见坑点 43）。★`_file_lock` 用 `_open_lock_handle` 打开锁文件，对 Windows 瞬时 EACCES 短重试（workers>1 并发出书必现，坑点 87） |
| `core/epub_generator.py` | 渲染打包段：_chapter_to_xhtml / _build_opf / _build_nav / _extract_sections / _wrap_poetry / _annotate_semantic_blocks / _CSS / save_epub_output|from_text|from_file（v2 均走 pipeline）。**公式渲染**（2026-11-29，坑点 86）：markdown 之前 `hold_math_spans`、之后 `_math_to_mathml`（`latex2mathml` 转换 + `_repair_mathml_children` 修补 3.81 的非法子元素 + 裸 `&` 转义；失败降级 `span.math-raw`），`_build_opf` 按 `_md_has_math` 写 `properties="mathml"`；`_XhtmlBalancer._ALLOWED` 必须同时含 XHTML 与全部 MathML 元素 |
| `core/epub_validator.py` | validate_epub：epubcheck 0错0警硬验收（ASCII 临时副本校验） |
| `core/mineru_api.py` | MinerU 云客户端：ZIP→`_parse_zip_with_images`（图块落 `![](images/<sha>)`、只取被引用的图）、`_store_images`（按内容哈希落 `<out>/assets/images/`，共享库、认魔数拒坏图）；file-urls/batch 上传→轮询→ZIP→content_list 按页切分（≤200 页/块）；多块**并行**上传/轮询（`MinerUClient(max_concurrent)`，adapter 接线默认 2，2026-09-05——大书整本文档级不再串行叠加等待）。**公式取值口径**（2026-11-29，坑点 86）：`_NON_TEXT_KEYS` 剔除 `text_format`/`path`/`latex`/`equation` 等结构字段，`_walk_text` 遇 `latex` 字段输出 `$..$`、块级 equation 去 `$` 后再套 `$$`（防 `$$$`）；改 MinerU 解析/排查「公式没定界符或粘着 latex 字样」时读 |
| `core/mineru_cloud_adapter.py` | MinerUCloudEngine：文档级引擎（document_level），usage 按文档一条（extra.batch_pages） |
| `core/desktop_notify.py` | 托盘气泡通知（Shell_NotifyIconW NIF_INFO）+ Notifier 限流策略（改通知口径/样式时读） |
| `core/tray_icon.py` | pystray 托盘图标封装：菜单（显示/退出）、气泡 hwnd·uid、图标用项目 QQ_...ico（改托盘行为时读） |
| `core/ui_icons.py` | UI 图标渲染：取系统图标字体（Segoe Fluent Icons → MDL2 兜底）按主题色光栅化成 PhotoImage + 缓存，emoji→图标字形映射（`NAMES`/`EMOJI_TO_ICON`/`tk_icon`/`glyph`/`split_emoji`）；字体缺失 `available()` 为 False 时所有调用方退回纯文字（加图标/换图标/排查图标不显示时读，见坑点 28） |
| `core/single_instance.py` | 单实例锁：命名互斥体判重 + 命名事件唤起（重复点桌面图标 → 唤起已有进程，不另开） |
| `core/xiaomi_ocr_adapter.py` | **Xiaomi-OCR-0 本地引擎**：vendor 资产，`local_server=True`；available 只探健康，can_start 检 auto_start/三资产/失败冷却30s；ensure_server 防重复子进程；实例锁串行推理；finish_reason=length 拒绝残文且错误账本保留 token（改本地引擎/响应完整性/冷启动时读） |
| `scripts/smoke_xiaomi_engine.py` | Xiaomi-OCR-0 端到端冒烟：走 `main._create_ocr_router` 真实装配路径跑一页，打印 primary/fallback 链/路径存在性/耗时/输出头——换引擎后先跑它 |
| `core/auto_dispatch.py` | **自动分发引擎（编排层）**（2026-11-26）：`AutoDispatchEngine` 按书把云端文档级引擎排成一链（2026-11-26 起只剩 `mineru`），**0 产出才换下一家**、`cancelled` 不换人、已提交无结果返回 `submitted_result_unknown` 且不换家；`active_engine_id`/`billing`/`chunk_pages` 让上层拿到真实计费口径。改分发顺序、排查云端选择/重复提交保护时读，配套 `tests/test_auto_dispatch.py` |
| `core/ocr_router.py` | 引擎路由/降级、DPI、document_level、本地预热；两条逐页链接受健康或可启动引擎。share_worker_state 共用账本与同主引擎熔断；切换文件前绑定旧引擎记录，半开仅1个探针（改路由、并发记账/熔断/冷启动时读） |
| `gui.py` | Tkinter 主界面：**处理历史台账**（2026-11-27：`history_*` 纯函数 + `history_read_ledger`/`history_read_logs` 只读查询、`_build_history_tab` 8 列 + 搜索防抖 + 筛选 + 分页 + 详情 + 只读三件套、四态；2026-11-28 新增 `history_read_export_rows`/`history_export_row`/`history_export_csv_text` CSV 工作清单导出（当前筛选全量行、UTF-8 BOM、只读库），主界面按钮分区为「产出格式 / 并发与重跑」、导入区「跳过库里已完成的书（开始前）」（改历史导出/按钮布局时读，配套 `tests/test_history_ledger.py`）；数据源 `output/batch_ocr.db` 的 `files` 表，旧 `.gui_history.json` 仅「旧批次」只读展示；改历史页/台账查询时读）；用户清单/导入栏/结算页（`settlement_snapshot` 快照渲染 + 「完成记录」入口）、批次完成效果面板（`_refresh_result_panel`）、OCR 精度区（`_build_precision_section`/`_render_precision_section`/`_save_precision_settings`，模型通用，跟随 OCR 槽位）、图标体系（`_icon` / `_btn(icon=)` / `_section(icon=)` / `_caption` / `_inline_icon` / `_titled_box` / `_plain_btn` / `_add_tab`；日志 emoji 由 `_append_log` 按 `split_emoji` 分段打 `icon` tag 换字形）、批次完成态（改队列交互/结算页/导入栏自动清空/完成面板/精度设置/加图标/改工作模式时读）；**多批次批次页签**（`_build_batch_tab`/`_start_batch`/`_launch_batch`/`_run_batch_task`/`_stop_batch_task`/`_drain_batch_queue`/`_tick_batch_panel`——改批次面板、并发上限、批次日志前缀时读） | ★**工作模式已合并（2026-10-11）**：原「标准流程 / 自定义」两个单选已删除（`mode_var`、`_on_mode_change` 一并移除），改为常驻勾选；2026-11-28 起「处理流程」区只留 `文本识别` / `文档生成` 两个环节勾，`强制 OCR（跳过可复制文本）` 移到「并发与重跑」区（仍在文本识别环节生效，对应 `--force-ocr`）；`_run_process` 直接按勾选取 stages。历史条目改存 `stages` 列表，旧条目（只有 `mode`）由 `_entry_stages()` 还原为全流程——**绝不能还原成「一个都没勾」**，否则「重新处理」一点就报「请至少选择一个环节」 |
| `scripts/regress_v2.py` | §8 回归验收（108 本口径，K6 门槛） |
| `docs/CUDA_ENV.md` + `scripts/cuda_report.ps1` | **CUDA/GPU 环境地图 + 一键体检**：GPU/驱动、llama.cpp CUDA 后端与运行时位置、`vendor/models` 下各本地 VL 权重、4 个 Python 解释器各自 torch/onnxruntime/paddle 的 CUDA 状态、装新模型走哪条路（GGUF→llama.cpp / HF→哪个 CUDA venv / ONNX-gpu）、6GB 显存预算与坑点。**装新模型、排查「GPU 没生效」、换机器时先读它 + 跑 `scripts\cuda_report.ps1`，不要全盘乱找**。★脚本路径以 `$PSScriptRoot\..\vendor` 解析（10-08 修：此前写死已废弃的 `D:\tmp\hyocr15\llamacpp\rt`，导致每次误报"hunyuan-ocr 会不可用"）；**枚举 gguf 走 cmd 口径**，本机 PowerShell `Get-ChildItem -Filter *.gguf` 会静默漏目录 |
| `docs/xiaomi_ocr0_feasibility.md` + `docs/engine_retention_plan.md` | **引擎迁移预案（待执行，未改代码）**：① Xiaomi-OCR-0 接入评估（已核实 0.8B/Qwen3.5-VL、OmniDocBench 96.83、必须走 llama.cpp GGUF、改动点定位到行、GLM 退役面）；② PaddleOCR vs HunyuanOCR 留卸决策（实测全历史 hunyuan 仅 1 页 / paddleocr 365 页、显存互斥、每批次 20~105s 预热开销）。**换主引擎、退役 GLM-OCR/hunyuan、卸载引擎前必读** |
| `model_cards.json` | struct_cards（结构层）+ visual_cards。★结构层换模型/换端点后先探针验「content 非空且可解析」（200 不算数，坑点 62）；★降级缓存 6h TTL，救回降级的书要先挪走缓存再 `--stages output --force`（不烧 MinerU 额度，坑点 62） |
| `config.yaml` | ocr.engines 档位 |
| `AGENT_WORKFLOW.md` | AI Agent 通用工作流规范（项目固化权威副本，AGENTS.md 顶部有摘要接线）——判定任务 S/M/L 分级、五阶段流程、COMMIT-DISCIPLINE、push 门禁时读 |
| `docs/quality-audit-2026-10-07.md` + `.trellis/spec/backend/runtime-regression-contracts.md` | 质量审计/已完成修复及当前回归契约（改文本兜底、输出归属、引擎响应、并发记账与冷启动时读） |
| `tests/test_output_identity.py` + `tests/test_xiaomi_engine.py` + `tests/test_router_worker_state.py` | 四项修复的离线回归与并发断言（改上述运行契约后读并跑） |
| `scripts/audit_books.py` | 存量成品离线体检：只读扫 `output/books/markdown/*.md`，输出 review/warn 两级可 grep 清单到 `output/quality_audit/`（排查「这本能信吗」、改重复/残留判据时读；配套 `tests/test_audit_books.py`）。**11-10 起 DB 只读富化**：需复核书标「源文件缺失」（识别未完成/重复类没源就修不了，18 本 ⚠️ 书只有 1 本源在盘）、报告末尾附「未完成书清单」（非 done 或有 pending/error 页，含源在盘标记，源缺失的排前面） |
| `scripts/health_report.py` | **项目健康度自检**（11-18）：只读、默认零网络、报告脱敏落 `output/quality_audit/health_<stamp>.md`；六组检查（解释器/Key/配置死键/引擎资产/GPU/数据）+ `--probe` 免费鉴权探活（MinerU `/api/v4/quota`、结构层 `/models`，**不消耗解析额度**）；死键清单把坑点 36 编码成可执行检查。换机器恢复、排查「Key 为什么没用」、改体检判据时读，配套 `tests/test_health_report.py` |
| `core/quality_scan.py` | **成品内容质量判据单一出口**（11-18）：`scan_markdown` / `classify` / `quality_tier`，交付侧（pipeline 写 `report["content_quality"]`，**不进 delivery_verdict**）与 `scripts/audit_books.py` 共用；改判据只改这里，配套 `tests/test_quality_scan.py` |
| `core/generation/metadata.py` | **版权页元数据**（11-18）：前 5 页抽作者/出版社/年份/ISBN，抽不到留空绝不猜；接进 `_build_opf` 的 dc:publisher/dc:date（`OUTPUT_RULES_VERSION` 4→5）。改 EPUB 元数据时读，配套 `tests/test_metadata.py` |
| `core/prompts.py` + `prompts/` | **提示词资产**（11-18）：`xiaomi_ocr`（直接生成正文）与 `structure_system` 两组 v1；首行版本头 `<!-- version:N｜日期｜说明 -->`；加载失败抛 `PromptAssetError`，调用方降级兜底、体检报失败；`scripts/prompt_eval.py` 只做快照 diff（**不做效果评估**） |
| `scripts/search_books.py` | **成品全文检索**（11-18）：FTS5 trigram，≥3 字走索引、2 字回退 LIKE，索引落 `output/.search/index.db`；本机 385 本/80145 段。另 `docs/RESTORE.md` 是换机恢复清单（vendor/epubcheck/字体/.env/output 均不在 git） |
| `scripts/latex_delim_backfill.py` | **存量 LaTeX 定界符回填**（2026-11-29，坑点 86）：零额度零 LLM，对 mineru 页调 `delimit_bare_latex` 补 `$..$` 并清 `latex` 标记，`ocr_text`/`ocr_md_text` 同值写；默认 dry-run，`--apply` 才写库（自动备份 `output/batch_ocr.backup_before_latex_backfill.db`）。改公式回填规则、排查「老书公式还是残骸」时读 |
| `scripts/reoutput_books.py` | **存量成品从缓存重输出修复**（11-10）：选 audit 报告里重渲染可修的书 → 归档旧副本（可恢复搬移+MANIFEST）→ `main.run_output(force=True)` 重生成。零 OCR 额度零 LLM（源 PDF 不在盘也能跑，见坑点 56）。`--dry-run`（默认）只看计划；`--include-error` 带出 error 可恢复书；`--include-repeats` 带出重复块书（坑点 57 修复后）；`--formats` 默认 md,txt,epub。跑完必须重跑 audit_books 复验 |
| `scripts/verify.ps1` | 一条命令验收：F821 唯一阻断项 + venv 依赖 + 混合行尾 + pytest 全量，显式固定两套解释器；`-Quick` 跳过 pytest（改完代码跑它） |
| `.gitattributes` + `.env.example` | 行尾口径（坑点 28）与现行 API Key 键名模板（换机器/重装时照着填，值只进 `.env`） |
| `main.estimate_batch_plan` / `main.format_batch_preview` | 批次前预览的纯估算与**单一文案出口**（改份数口径、切块书目展示时读；配套 `tests/test_batch_preflight.py`） |

## 配置

- **结构层**（`model_cards.json → struct_cards.layers`，env 兜底 `STRUCT_LLM_*`）：有序多层 LLM，逐层降级。
  - **现状（11-25 定）**：L1 纪元律动 `hy4`（`https://tokenrhythm.studio/v1`，显式 `reasoning_effort:"none"`）+ L2 DeepSeek 官网 `deepseek-flash`（V4.1-Flash，`https://api.deepseek.com`，**effort 只认 low/high/max**，配 `low`；Key 走 `api_key_env=STRUCT_LLM_KEY_DEEPSEEK`）。L1 遇 content_filter 拒答（政治内容书常见）由 L2 接住，坑点 62⑥⑦。原 SenseNova 两层（共用同 Key、互抢 rpm/tpm）与 L3 deepseek-flash 已移出卡片。★**`reasoning_effort` 的接受度按模型而异、不按端点**（更正坑点 29②）：deepseek-flash 传 none → 400 `UNSUPPORTED_FIELD`；glm-5.3 传 none → 400 `REASONING_REQUIRED`；**hy4 传 none → 正常返回严格 JSON**。换模型后先探针实测。
  - **推理模型关思考**：接受 `none` 的模型必须显式 `reasoning_effort:"none"`，否则 token 全烧在 `reasoning_content`、正文恒空（坑点 7）；**探针判据＝content 非空且能解析成 JSON，HTTP 200 不算通过**（推理模型 200 也能把正文烧没，见坑点 62）。
  - **Key 只存 .env（gitignored），绝不进 git 跟踪文件**。独立脚本必须先 `load_env()`，否则层判空全降级。
  - 未配层 → 降级出书（GLM 标题或整本一章），不假装成品。
- **引擎路由配置**（`config.yaml`）：`ocr.engines.fallback_order` 控制逐页 fallback 链顺序（默认 `xiaomi-ocr→paddleocr→rapid-ocr`，卡片 id；文档级引擎不进链；**残留的 `glm` 短键仍会归一化后按「未构建成功」跳过**，老配置不必手改）；`ocr.engines.xiaomi.{enabled,preheat}` 控制本地 Xiaomi-OCR-0（preheat=false 则批次开始不预热，按需拉起）；`ocr.circuit_breaker.{failure_threshold, cooldown_seconds, max_cooldown_seconds}` 控制熔断（默认 5 次 / 30s 起步，反复熔断冷却翻倍封顶 300s）；`ocr.document_fallback_wait_seconds`（默认 120s）控制主引擎冷却/熔断时等待恢复的上限；`ocr.auto_dispatch.document_order`（2026-11-26 起默认 `["mineru-ocr"]`，卡片 `extra.document_order` 可覆盖）控制**自动分发**的云端顺位；`ocr.engines.mineru.{fallback,pending_abort_seconds,max_inflight}` 控制**文档级兜底链与账号串行**（顺位只剩 mineru；pending 超限直接抛 timeout 交下一档，0=关闭止损；`max_inflight` 默认 1 = 同一账号同时只跑一个上传任务）；`ocr.quality_gate.enabled`（默认 true）控制 OCR 质量门——任一引擎输出被 `assess_ocr_quality` 判乱码即转失败走兜底（**纯文本分支全引擎生效**，含 paddle/rapid 主引擎与兜底各层、MinerU 回填页；带图截断检测按 `_TRUNCATION_GATE_ENGINES`（glm/xiaomi/hunyuan）判定；坑点 23，可关）。MinerU 日额度多处可见（**2026-10-08 起按「份文件」口径，单点常量 `gui.MINERU_DAILY_FILE_CAP=5000`，聚合用 `Database.get_mineru_daily_files`（COUNT 当日 mineru 提交数）**）：GUI 用量页右上角「今日 MinerU：N / 5,000 份」（已用视角）+ 结算页/主界面批次完成面板「MinerU 今日剩余：N / 5,000 份」（剩余视角 `mineru_quota_text(remaining=True)`，2026-08-28 加）+ 运行日志里 run_workflow 开始时的 `[额度]` 行与完成后的资源消耗汇总行（用户口径：写日志+结果页展示即可，不做更多专属 UI）。★旧方法 `get_mineru_daily_pages`（SUM `extra.batch_pages` = 页数）保留但**不再用于额度展示**——它统计的是「这份文件多少页」，不是计费单位，据此展示会与后台严重不符。★`GET /api/v4/quota` 的 `user_left_quota: 0` 是**付费余额**、免费用户恒为 0，**不能用来判断 MinerU 能否使用**。
- **默认输出格式**（gui.py 主界面与重输出面板的 `out_*_var`/`ro_*_var`）：默认勾选 **MD + TXT + EPUB**（**2026-10-10 起 EPUB 恢复默认勾选**——原先因「章节遇畸形 XHTML 整章降级为纯文本」默认关闭（见坑点 30），表格 thead 嵌套修复（坑点 38）后做过语料级复核：58/58 本 epubcheck 0 错 0 警，与 MD/TXT 并列产出；不需要时手动取消）。CLI `--formats` 默认仍是 md。
- **GUI 行为**（`config.yaml` 的 `gui:` 段，gui.py `_load_gui_config` 读取，缺字段用内置默认）：`tray.{enabled, close_to_tray}`（默认开）——关窗=收进托盘后台继续，真正退出走托盘菜单「退出」；`notifications.{enabled, min_interval_seconds}`（默认开，同类 10s 限流）——通知口径见坑点 18。
- **OCR 精度**（`model_cards.json` 卡片 `extra`，GUI 模型配置页工作槽位正下方「OCR 精度」区，**模型通用**——自动作用于当前选中的 OCR 引擎卡片）：`render_dpi`（0/缺失 = 引擎内置默认；>0 显式覆盖，`main._inject_card_precision` 注入引擎实例，`OCREngineRouter.get_recommended_dpi` 优先读它——GLM/Hunyuan/Paddle/Rapid 全部适用）；`image_quality`（90~98，JPEG 质量，默认 95）与 `image_format`（`"png"` = 强制无损，体积约 3~5 倍）——仅对送图引擎 GLM / Hunyuan 生效（本地 Paddle/Rapid 直接读原图，MinerU 上传 PDF 原件，均不适用）。改完下一批次生效；卡片池副标题会显示覆盖摘要（`150 DPI · 无损 PNG`）。区里「自检送图规格」按钮零 API 调用：本机把样张（导入清单第一个文件第 1 页）按「当前设置 vs 引擎默认」各渲染+编码一次，列出像素/送图体积对照——参数生效点（fitz 渲染、PIL 编码）全在本机，对照差异即生效证据；注意混合 PDF 会把 OCR 页 DPI 压到 ≤144、已缓存页不重渲染（须勾「忽略缓存」/「强制 OCR」）。
- **封面 AI 背景**（可选，**2026-11-27 起默认关**）：开关单点定义在 `config.yaml output.cover.ai`，由 `core.generation.cover.cover_ai_enabled()` 读取；GUI「输出与并发 → 产出」栏「AI 封面背景（默认关）」勾选即写回该键（`_save_cover_ai_enabled`，只改那一行保留注释），GUI 子进程与 CLI 共用同一份配置；`BATCH_OCR_COVER_AI=1/0` 是临时覆盖（测试/命令行），优先级高于 config。关掉即退回程序化三模板；`SENSENOVA_API_KEY` 只存 `.env`（`load_env()` 读取，进 git 的只有键名）；字体可用 `BATCH_OCR_COVER_FONT` / `_BOLD` 覆盖（默认 `output/assets/fonts/LXGWWenKai-Regular.ttf`，本机资产、`output/` 已 gitignore）。**测试默认关 AI**（`tests/conftest.py`），否则本机 `.env` 有 Key 会让单测真调生图接口。
- 向后兼容：缺字段不崩（C10 有测试）。

## CLI

```powershell
python main.py --input ./pdfs --output ./output
python main.py --input ./pdfs --output ./output --formats md,epub
python main.py --input ./pdfs --output ./output --formats md,epub,txt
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

`--formats`：`md`（默认）/ `epub` / `txt`，任意组合逗号分隔（如 `md,epub,txt`，CLI 已校验非法值）。输出：`output/books/markdown/{name}.md`、`output/books/epub/{name}.epub`、`output/books/txt/{name}.txt`（旧布局由 `output_identity.migrate_legacy_layout` 自动迁移）。
`--stages`：`recognize,output`（默认），可只跑 output。`--force` 忽略缓存；`--force-ocr` 强制硬识别。报告落盘当前由 `GenerateOptions.save_report_path` 控制，CLI 没有 `--save-report` 参数。
`--file-engines`：按书选模型 manifest（见上文「按书选模型」）；不传＝整批同一张卡，行为与旧版一致。`--auto-lanes [N]`：按书把文件分给 N 个不同引擎并行（默认 4，0/不传＝关闭；显式 manifest/行级选择仍优先，缺 Key 的卡不进池）。`--pause-granularity`：目前仅 `book`（一本书全部块落库后才停）。GUI 用户清单行级下拉 + 「本批模型」自动生成该 manifest 并追加参数；续跑时 manifest 丢失则回退 `files.ocr_card`。`--auto-lanes` 与 `--file-engines` 同时传：清单里显式指定的书走清单，其余自动分配。

## 坑点表（完整清单移至子文档）

修改 OCR、识别回退、质量门或输出交付前，阅读 [docs/CONTEXT_PITFALLS.md](docs/CONTEXT_PITFALLS.md)。编号保持稳定；主文档仅保留当前架构与索引。

## 回归（scripts/regress_v2.py）

`python scripts/regress_v2.py`（全量 ~14min；`--sample N` 快速验证；`--skip-baseline`）。输出 `output/regression/{epub,reports,cache,summary.json}`。第 6 轮（2026-08-17）全达线：epubcheck 108/108、结构 104/108、守恒 108/108、交付 107/108、缓存确定性/no_chapters 防漏/无 LLM 基线全绿。4 本结构不可用均为物理极限（章头不在 OCR 文本，质检门拒绝幻觉锚点是正确行为）。

## 数据库约定

SQLite WAL + `threading.Lock()`，所有写操作走 `Database._exec`；改 schema 必须加 `_migrate_tables`。db 引擎字符串存 `glm`/`paddleocr`/`rapid`/`mineru`（非卡片 id）。

**云端提交账本 `ocr_submissions`**（2026-11-26）：一行 = 一次「向云端提交解析任务」，字段 `submission_id / file_id / engine / pages_json / status(submitted|unknown|resolved|cancelled|lost) / last_polled_at / poll_attempts / billing_units / idempotency_key UNIQUE / owner / lease_until`；读写方法 `record_submission`（UPSERT 幂等）/ `heartbeat_submission` / `get_recoverable_submissions` / `claim_submission` / `finish_submission[_by_key]` / `list_submissions`。**写入在发请求之前**（sink 回调），故进程被强杀也留得下「远端可能有任务」；重跑先按 ID 取结果（`main._recover_cloud_submissions`，识别前 2.4 步），取不到才重传。改云端提交/恢复/租约时读，配套 `tests/test_submission_ledger.py`（坑点 76）。

_（2026-09-06 之前的用户待办已全部完成并归档，不再列出；历史见 git log。）_
