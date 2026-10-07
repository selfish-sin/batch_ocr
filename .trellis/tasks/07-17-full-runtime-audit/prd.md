# 四项运行缺陷修复（2026-10-07，当前授权范围）

用户已要求「四项还未处理……处理完」。以当前 CLI/Tkinter、MD/TXT/EPUB 实现为准。
下方七月内容仅保留历史记录；本节取代其范围、验收与禁止提交等旧约束。

## 当前需求与验收

1. P1 同名输出：CLI 批处理、跨批次及 GUI 重输出共用来源归属管理；不同来源不覆盖，缓存校验页内容和成品摘要。同来源保持名字稳定；无归属旧成品保留，不贸然覆盖。覆盖并发、三格式及缓存篡改测试。
2. P1 截断响应：Xiaomi 的 finish_reason=length 不计成功、不交付残文，记录真实 token 和结构化 truncated_response，由现有路由继续兜底；不重复相同请求。覆盖正常、空、异常 JSON、截断以及实际路由降级。
3. P2 记账：线程镜像共享明确的用量容器；重复 drain 不丢、不重复，产生记录时绑定文件上下文，云引擎用量也不能串到下本书。镜像共享主引擎熔断状态，半开并发只放行一个探针。
4. P2 冷启动：available 保持轻量健康探测；有完整资产且 auto_start=true 的本地兜底可以进入 ocr_image 自启动；启动失败落下一层，正常链和 fallback-only 一致，推理序列化。

约束：不改生产 DB/模型卡/用户历史；不发送真实模型请求；不进行 GPU 加载；不增加第三方依赖；一个逻辑单元一个本地 commit，未经授权不 push。
验收：每项定向回归通过；全量 pytest、compileall、CLI help、pip check 通过；同步 CONTEXT、运行回归规范及审计报告。

## 历史范围（已过时）

# 全项目可运行性排障

## Goal

以当前已收缩的 Tkinter + CLI 版本为基线，在保留用户现有未提交改动的前提下，修复阻碍启动、OCR、缓存、输出、配置和打包的缺陷，并建立可重复的离线回归验证。

## Background

- 用户要求查找 bug、确保当前功能都能正常使用，并已自行完成压缩包备份。
- 当前版本明确只保留 OCR 双引擎、PDF 文本层、SQLite 缓存、Markdown 输出、GUI/CLI、历史重输出、模型配置、用量与日志；上一轮已明确删除 AI 校订、翻译、术语表及 TXT/PDF/DOCX/HTML 旧输出。
- 根目录 Web/Job/Revision 重构 PRD 尚未实施，不是本次交付基线。
- 初步验证已通过 Python 编译、模块导入、CLI `--help`、依赖一致性、实际 TkinterDnD GUI 构造，以及 RapidOCR 图片 + PDF 文本层 + SQLite + Markdown 离线全链路。
- 仓库没有现成测试套件，虚拟环境也未安装 pytest；本任务采用标准库 `unittest` 建立无需新增运行依赖的回归基线。

## Requirements

- R1：CLI、GUI 和启动脚本使用当前真实参数与入口；不展示或传递已删除功能。
- R2：图片和 PDF 均可完成识别；可复制 PDF 默认抽取文本层，只有 `--force-ocr` 才强制硬 OCR，`--force` 只控制缓存重跑。
- R3：GLM 成功结果的纯文本、Markdown 原文、坐标、置信度和引擎信息在 PDF 并发路径中完整写入数据库；GLM 失败按结构化 `error_type` 降级到 RapidOCR。
- R4：缺 API Key、429/cooldown、network/server error、sensitive content、空结果和本地引擎不可用均有明确且可测试的行为，单页失败不导致无关文件崩溃。
- R5：扫描过滤、同名文件输出、缓存命中、强制重跑、失败页、运行状态、日志和用量记录行为一致且可验证。
- R6：GUI 标准/自定义流程、拖拽、停止/跳过、历史、缓存重输出、用量、模型卡片、连接测试和窗口关闭均有真实后端路径。
- R7：`config.yaml`、`README.md`、`CONTEXT.md` 只描述当前能力；配置项必须有代码读取点，否则接通或删除。
- R8：构建脚本与 PyInstaller 配置只引用当前存在的入口、模块、依赖和数据文件，并使用项目虚拟环境。
- R9：数据库保持 SQLite WAL + `threading.Lock()`；写操作集中在 `Database` 的锁保护接口中，schema 改动必须走 `_migrate_tables`。
- R10：不恢复已删除旧功能，不实施 Web 重构，不调用会产生费用的真实 API，不创建 Git 分支、不提交、不回退现有改动。

## Confirmed Defects

- D1：`start.bat` 仍展示 AI 模式并传入当前 CLI 不支持的 `--translate` / `--noclean`。
- D2：`build.spec` 和 `build.bat` 仍引用已删除的 glossary、AI、DOCX/PDF 模块与依赖，且构建没有稳定使用项目虚拟环境。
- D3：GUI 通用模型连接测试动态导入 `openai`，但当前依赖清单已移除它。
- D4：`CONTEXT.md` 与 `README.md` 大量描述已删除能力和过期行号；`config.yaml` 的 `report_failed_pages` 未被使用，`preprocess.denoise` 没有传入预处理器。
- D5：`run_recognize()` 用 `force` 阻断 PDF 文本层路径，使“忽略缓存”错误地变成“强制硬 OCR”。
- D6：PDF OCR worker 返回值没有携带 `md_raw` 和 `words`，导致 GLM 的 Markdown 原文与坐标在写库前丢失。
- D7：项目缺少回归测试，关键路由、数据库、缓存、输出和 GUI 命令契约没有自动保护。

## Acceptance Criteria

- [ ] AC1：`compileall`、核心模块导入、CLI `--help`、真实 TkinterDnD GUI 构造全部通过。
- [ ] AC2：标准库测试覆盖扫描、文本层/强制 OCR 分流、OCR router 错误降级、GLM 元数据透传、数据库迁移与并发写、缓存/强制重跑、同名输出和 Markdown 生成，并全部通过。
- [ ] AC3：使用本地 RapidOCR fixture 完成图片与可复制 PDF 的扫描、识别、SQLite 持久化和 Markdown 输出；不触发真实 GLM 请求。
- [ ] AC4：GUI 构造出的当前命令只含有效 CLI 参数；启动菜单、GUI 启动脚本和调试脚本均使用项目虚拟环境并指向有效入口。
- [ ] AC5：模型连接测试不依赖未声明包，并能离线 mock 认证成功、401、429、超时与无 key 情况。
- [ ] AC6：当前配置项逐项可追踪到代码读取点，未使用项已删除；README/CONTEXT/构建说明与源码一致。
- [ ] AC7：PyInstaller spec 的静态引用全部存在；若安装/构建 PyInstaller 后可在合理时间内完成，则执行构建并验证产物启动，否则明确记录唯一剩余人工项。
- [ ] AC8：最终工作区保留用户原有修改，不执行 Git 备份、分支、提交或回退操作。

## Out of Scope

- AI 校订、翻译、术语表及 TXT/PDF/DOCX/HTML 旧输出。
- Web 工作台、React、Job/Revision 新架构。
- 会产生费用或写入外部系统的真实 API 验收。
