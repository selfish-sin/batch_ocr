# Tasks：删 PaddleOCR 云 + 并发真旋钮 + 批次面板重做

- [x] T1 删除 paddle-cloud 全链路（`core/paddleocr_api.py`、`core/paddleocr_cloud_adapter.py`、
      main / auto_dispatch / engine_lanes / ocr_router / text_utils / database / xf_ocr_adapter /
      config.yaml / model_cards.json / gui.py / 7 个测试文件）→ commit `54496ef`
- [x] T2 `core/account_gate.py`：按「引擎+账号」的进程级信号量，容量 = `max_inflight`（默认 1），
      包住 提交→轮询→下载 全程；同线程可重入；退避 sleep 在闸门外
- [x] T3 MinerU 接入闸门：块并发 `min(max_concurrent, max_inflight, 块数)`；
      `--cloud-inflight` CLI；config `ocr.engines.mineru.max_inflight=1`；卡片默认 2→1
- [x] T4 GUI 并发区重做：场景预设（最稳/快一点/只跑本地/自定义）+ 三个真旋钮 +
      「本次生效」一行；删掉对云端无效的「预渲染」；文档级主引擎时「单页并发」置灰
- [x] T5 行级模型文案：「跟随本批 · <本批模型>」，改本批模型即时刷新
- [x] T6 内置卡可删：删除写入 `removed_builtins`，不再自动补回；最后一张卡拦截
- [x] T7 单家引擎时自动退回单卡模式（`--auto-lanes` 不再让 `--workers` 失效）；
      `_auto_lane_count` 在 `lane_order` 只有一家时返回 0
- [x] T8 测试：`AccountGateTests`（可重入/跨账号不阻塞）、`AccountSerializationTests`
      （两本书不重叠、块并发 4 也串行、退避不占闸）
- [x] T9 文档回写：CONTEXT.md（当前状态/引擎表/兜底链/配置/索引）、CONTEXT_PITFALLS 坑点 77
- [x] T10 验证：全量 pytest、`scripts\verify.ps1 -Quick`、GUI 面板冒烟（构造界面 + 预设联动 +
      命令行参数 + removed_builtins 不补回）

## 追加（2026-11-26 深夜，用户二次确认口径）

- [x] T11 池改回 4 家云按质量排位：`mineru-ocr → xf-ocr → modelbest-ocr → siliconflow-ocr`；
      `AUTO_LANE_PAGE_CAP=300` + `auto_lane_page_cap()`（文档级不限页数）
- [x] T12 `AutoBookQueue` + `main.run_auto_lanes`：每条 lane 一次一本、跑完领下一本；
      行级手选固定给对应卡片（不被动态改派）
- [x] T13 三家逐页云（xf / modelbest / siliconflow）接 `account_gate`，容量 =
      `--cloud-inflight`（默认 2）；`_CLOUD_INFLIGHT` 进程级，lane router 与主卡同值
- [x] T14 界面口径对齐：「同时跑几本书」= lane 条数（`--auto-lanes = min(同时跑, 引擎数)`）；
      预设改「自动分发（2/4/1）/ 最稳（1/1/1）/ 只跑本地 / 自定义」；生效值行写 lane 语义
- [x] T15 验证：全量 pytest 941 passed；GUI 面板冒烟（默认 2/4/1、4 条 lane、调 2 只开 2 条、
      非自动卡不带 `--auto-lanes`）；`verify.ps1 -Quick` VERIFY OK

## 验收对照（PRD §5）

- `grep -ri "paddle-cloud"` 源码/配置/测试：仅剩 gui.py 的退役名单与历史文档 ✔
- 面板每个旋钮都对应真实命令行参数；底部「本次生效」与子进程命令行一致 ✔
- 同一账号任意时刻只有一个任务在飞（单测锁定）✔
