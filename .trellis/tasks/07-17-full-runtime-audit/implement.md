# 当前实施计划（2026-10-07）

- [x] 输出归属、三格式统一发布、CLI/GUI 接线、跨批次/并发/篡改回归（eb9fb72；30 定向用例通过）。
- [x] Xiaomi 完成标记校验、错误记账与兜底回归（ea58f94；53 定向用例通过）。
- [x] 共享记账/文件上下文/熔断状态、半开单探针回归（de71dd0；75 定向用例通过）。
- [x] 本地兜底的可启动判定及推理串行、冷启动/失败/禁用回归（ce1be19；75 定向用例通过）。
- [x] 全量 pytest 406 passed、6 warnings、16 subtests passed（145s）；venv compileall、CLI help、pip check 通过；规范/CONTEXT/审计报告回写完成。

2026-10-07：四项全部验收。GPU/真实长页精度、全量书籍、完整 GUI 人工及打包未做，见审计报告。保留 .gui_history.json、model_cards.json、_jobs/ 的用户状态；无 push。

验证使用临时 SQLite、临时输出与 mock HTTP；回滚以逐项 git revert 为单位。以下旧计划仅供历史追溯。

# 全项目可运行性排障实施计划

## 1. 建立回归基线

- [ ] 新建标准库 `unittest` 测试目录和临时 fixture helper。
- [ ] 固化当前已通过的编译、导入、CLI help、真实 GUI root 构造检查。
- [ ] 为 D1-D6 逐项添加会在当前代码上失败的回归测试或静态契约检查。

## 2. 修复核心 OCR 与配置

- [ ] 分离 `force` 与 `force_ocr`：缓存重跑不改变 PDF 文本层选择。
- [ ] PDF OCR worker 透传 `md_raw`、`words`、置信度、引擎及 fallback 字段。
- [ ] 接通 `ocr.preprocess.denoise` 的参数传递；删除未使用的 `report_failed_pages` 配置和函数参数。
- [ ] 验证图片/PDF、错误页、fallback、缓存命中、强制重跑、同名输出和运行状态。

## 3. 修复 GUI、启动与模型连接

- [ ] 修正 `start.bat` 当前菜单和参数；统一 GUI/debug 脚本的虚拟环境入口。
- [ ] 用已声明的 HTTP 依赖实现连接/模型列表请求，覆盖 key 缺失、认证失败、限流、超时、非 JSON 响应。
- [ ] 验证 GUI 标准/自定义命令、拖拽 root、历史重输出、用量读取、停止/跳过和关闭流程。

## 4. 修复打包与文档

- [ ] 收敛 `build.spec` 的 datas/hiddenimports/excludes，移除已删除模块与依赖引用。
- [ ] 让 `build.bat` 使用 venv，并更新产物说明为当前 CLI/GUI 实际能力。
- [ ] 重写 `CONTEXT.md` 当前架构、行号、数据流、CLI 和坑点；同步修正 README/config 注释。

## 5. 完整验证

- [ ] `venv\Scripts\python.exe -m compileall -q main.py gui.py core tests`
- [ ] `venv\Scripts\python.exe -m unittest discover -s tests -v`
- [ ] `venv\Scripts\python.exe main.py --help`
- [ ] 真实 TkinterDnD GUI 构造后立即销毁。
- [ ] RapidOCR 合成图片 + 文本层 PDF 离线全链路，检查数据库与 Markdown 内容。
- [ ] `venv\Scripts\python.exe -m pip check`
- [ ] 静态检查配置键、CLI 参数、spec 数据文件/模块均有真实目标。
- [ ] 若可用，执行 PyInstaller 构建并对产物运行 `--help`；否则记录人工构建项。
- [ ] 使用 `trellis-check` 按 spec、数据流、错误处理和工作区边界复核。

## Rollback Points

- 核心 OCR 修复、GUI/脚本修复、打包/文档修复分三批独立补丁，任一批失败只撤销本任务对应补丁。
- 不删除数据库、不清理 output、不执行 Git reset/checkout/commit。
