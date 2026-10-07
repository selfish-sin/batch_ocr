# batch_ocr 质量审计（2026-10-07）

结论：作为单机批量 OCR 工具，功能积累和核心内容处理能力较好；输出身份、并发状态、模型响应完整性和可重复验证仍有明显缺口。值得继续迭代，优先保护内容与产物正确性，再做模块拆分。

本次基于 `2fd6218` 开始审计，读取当前源码、CodeGraph 调用关系并做离线复现。已提交的修复只涉及 `main.py` 与对应测试，没有修改用户已有的模型配置、界面历史和 `_jobs/`。没有修改生产数据库，没有启动 GPU 模型，没有 push。

## 现有优势

- 六阶段生成管线把内容收集、规整、证据、结构恢复、切章和渲染分开，MD/TXT/EPUB 共用结构结果；比三个格式各自处理更容易保持一致。
- 有文本层优先、逐页降级、文档级补漏、永久错误停止重试、内容质量门和空壳输出拦截。
- SQLite 使用 WAL、写锁与参数绑定；单本未捕获错误可隔离，避免中断整个批次。
- 有字数守恒、识别完整性和 EPUB 校验等交付判据，也已有较多回归用例。

## 本次已修复

| 问题 | 原因与修复 | 验证 | 本地提交 |
|---|---|---|---|
| 短章节标题仍可能被吞为空白页 | `_classify_pdf_pages` 用 `has_text`（默认 ≥20 字符）限制兜底表；改成所有非空文本都保留，OCR 分流阈值保持原样 | 真实 PDF 写入不可见 `Chapter One`，提取器将其归为 OCR 页，但兜底表必须保留标题 | `86a81c7` |
| `--repair-blank` 对 PDF 修复失效 | `pdf_to_images` 返回 `(page_num, ndarray)`，维护函数又套 `enumerate`，实际把元组送入空白检测；现在直接解包真实页码，只渲染目标页，并复用 `_blank_terminal_judge` 保住不可见标题 | 真 PDF 的第2页空白、不可见短标题、有 pending 页三种情况；检查引擎、正文、错误字段与阶段状态 | `47cc0ef` |
| 部分单元测试依赖真实配置与生产缓存 | 输出测试没有隔离结构层，可能调用真实 LLM 或读取旧缓存；参照既有测试模式隔离 `load_struct_layers` / `load_outline_cache` | 对两个测试文件拦截全部 `requests.Session.request`：29 tests passed，HTTP requests = 0（后续另加缓存失效用例） | `e5505d4` |
| 新识别正文没有刷新旧输出 | 输出缓存只检查 output=done 和文件存在；`--force-ocr`、失败页恢复和空白页修复未使输出阶段失效；现在重新进入识别或实际修复页面时标记 output=pending | 强制 OCR 和错误页续跑均确认 DB 与 MD 使用新正文；维护修复也使 output 缓存失效 | `0a61367` |

修复均以 S 级局部问题处理，未创建新任务，也未改动旧审计任务的状态。

## 剩余问题：有离线复现证据

### P1：跨批次同名书覆盖，并可能误命中另一书的缓存

位置：`main.run_workflow.output_name`、`main.run_output`、`gui.BatchOCRGUI._reoutput_one`。

`output_name` 只统计本次 `files` 中的同名数量。分别处理 `A/book.pdf` 和 `B/book.pdf` 时，两次均输出到 `markdown/book.md`；第二本覆盖第一本。再次单独处理 A，A 的 output 阶段仍是 done，只检查 `book.md` 存在，因此返回 B 的内容。GUI 缓存重输出直接取 stem，也没有处理身份冲突。

复现结果：`same_destination=true`、`destination_contains_B=true`、`rerun_A_status=skipped`。输入、数据库与输出均在临时目录；没有真实 OCR/LLM 调用。

建议做 M1 改造：统一 CLI/GUI 的产物命名及归属检查。为产物保存来源身份与内容指纹，既有同名产物属于其他源时使用稳定后缀；缓存命中校验来源和指纹。验收覆盖同批同名、跨批同名、GUI 重输出和并行处理。兼容既有文件名与输出路径需要先确定方案。

### P1：Xiaomi 返回被 token 上限截断的内容，仍记为成功

位置：`core/xiaomi_ocr_adapter.py:XiaomiOCREngine.ocr_image`。

请求固定 `max_tokens=4096`，响应处理只检查正文非空，没有检查 `choices[0].finish_reason`。模拟 HTTP 200、正常非空正文、`finish_reason="length"`：返回无 `error_type`、confidence=0.95，用量 status=ok。文本质量门识别不了这种语义上的漏文；下游守恒以已经截断的 OCR 正文为基数，也不能证明完整。

建议先补适配器响应完整性判定，再确定重试策略：截断返回可降级错误，或提高额度后有限重试，最终交给既有兜底链。验收需要真实长页样本和正常 `finish_reason="stop"` 的对照；也应检查保留的 Hunyuan 适配器是否有同类行为。本次只验证了模拟截断响应的处理缺口，没有测量真实模型截断率。

### P2：线程路由的用量共享在第一次汇总后断开，文件归属也丢失

位置：`main._thread_local_ocr_router`、`core.ocr_router.OCREngineRouter.take_usage`。

clone 直接引用 `base._fallback_usage`，而 `take_usage` 用 `self._fallback_usage=[]` 替换列表。首次汇总后 base 指向新列表，clone 继续向旧列表写；旧列表还保留已汇总条目。clone 的 `_usage_contexts` 也未与 base 共享。

确定性复现：clone 两次 Rapid 调用，中间各从 base 汇总一次；第一次得到1条但 file_id=null，第二次得到0条，clone 旧列表还有2条。可能少记调用、关联错书并积累内存。线程镜像还各自持有熔断状态；需要在同一次并发治理中检查半开探针是否真正只放行1个请求。

建议做 M1/M2 并发状态整理：使用明确的共享记账容器，把文件/页上下文在产生记录时固化，汇总原子地取走记录；共享主引擎的熔断状态。验收覆盖多次 flush、多文件多页并发、条目不丢不重、上下文正确和半开竞争。熔断半开竞争本次仅做静态检查，未把它列为已复现事故。

### P2：本地 Xiaomi 兜底冷启动时被 availability 过滤，无法按需拉起

位置：`OCREngineRouter.ocr_image` / `ocr_fallback_only` 与 `XiaomiOCREngine.available` / `ensure_server`。

router 在调用兜底前先检查 available。服务尚未运行时 available=False，因此跳过 Xiaomi；真正负责自动拉起的 ensure_server 位于 ocr_image 内，无法被执行。preheat=false、预热未完成或服务退出时可能暴露该问题。预热完成且健康时不受影响。

模拟主引擎失败、Xiaomi 健康检查False但可启动：最终返回 rapid，ensure_server 调用次数=0。

建议明确“已健康”和“可以启动”的区别：保留 GUI 的轻量状态探测，路由执行时给启用且资产齐备的本地引擎一次有界启动机会，失败后继续兜底。验收覆盖关预热、冷服务、缺权重、启动超时和已运行服务；涉及 router 与适配器，建议按 M1 规划。

以上离线探针保存在本机 `output/quality_audit/2026-10-07/reproduce.py`（运行产物，不进入 Git）。执行：

```powershell
python output/quality_audit/2026-10-07/reproduce.py
```

探针拦截真实 HTTP 请求，记录 `real_http_requests=0`。它也包含已修复的 force-ocr 输出缓存对照：现在 DB 与产物都采用新正文。

## 工程改进建议

| 优先级 | 现状与依据 | 建议 |
|---|---|---|
| 高 | README 仍描述已移除的翻译/校订、Markdown 唯一输出和过期默认引擎；backend specs 仍要求尚未落地的 `domain/store/app`、ErrorInfo、不可变 artifacts；07-17 任务仍为 planning 且清单未更新 | 对齐 README、当前规范和任务状态，明确已运行架构与未来设计。当前事实以 CONTEXT 和源码为依据；旧任务不要直接当作本次实施许可 |
| 高 | venv 没有 pytest；系统 Python 可以跑；没有跟踪的开发依赖清单、锁文件、CI 工作流或统一 lint/typecheck 配置 | 增加开发依赖和一个 `verify` 入口，使用项目解释器；分离主程序、Paddle worker、GPU 模型环境的锁定与重建方式；加入离线 CI |
| 中 | start.vbs 使用 venv，但 start_gui.bat 用 PATH 中的 python，build.bat 使用 PATH 中 pip/pyinstaller，打包提示仍依赖旧 glossary | 明确调试和打包解释器，先静态核查 spec 与当前资源，再实际构建验证；本次没有执行安装或打包 |
| 中 | 本次生产代码统计37个 Python 文件约17,254行，gui.py 5,377行、main.py 2,166行（修复前）；约44%代码集中在两个文件 | 按功能逐步拆分 GUI 配置/队列/重输出、识别编排/产物写入/用量服务；优先把 CLI 与 GUI 重输出共用的规则收敛，再拆文件 |
| 中 | 修复前统计75个 body 只有 pass 的异常处理器；模型卡损坏、缓存读写、报告落盘等存在静默路径 | 按影响审查，不把每个 pass 都认作 bug。必需配置/产物失败保留原因并可见，非必需缓存失败至少 debug/warning，回调失败保持降级 |
| 中 | 存在质量门与守恒，但没有直接证明原页内容全部识别；Xiaomi 新适配器本身缺专门响应契约测试，已有测试多集中于旧 Hunyuan 和路由装配 | 增加每个适配器的成功/HTTP错误/非法JSON/空正文/截断响应契约测试；补少量真实 PDF 边界 fixture。避免只 mock 分类器后断言下游 |
| 中 | 生成报告支持 `save_report_path`，CLI 却未接 `--save-report`；默认输出调用也没有设置落盘路径 | 为每本保存可追溯的交付报告，包含输入身份、失败页、结构与守恒、各格式结果；写报告失败也要可见。属于功能接线，单独设计 |

## 验证与边界

- 修复前：系统 Python `pytest tests` 为356 passed、6 warnings、14 subtests passed。
- 修复后：系统 Python `pytest tests` 为 **361 passed、6 warnings、16 subtests passed**（157.68秒）；定向识别/维护/输出测试也通过，新增真实 PDF 边界与重识别用例。
- 项目 venv：`compileall`、CLI `--help`、`pip check` 通过；`python -m pytest` 因没有 pytest 不可执行，没有假定系统 Python 与 venv 的验证等价。
- 本次未执行108本全量书籍回归、生产 GPU OCR、付费 API 精度验收、完整 GUI 人工走查或 PyInstaller 打包；现有测试通过不能替代这些验收。
- 保留用户原有 `.gui_history.json`、`model_cards.json` 与 `_jobs/`；生产数据库与既有书籍产物未用于复现。
- CodeGraph 初次 status 显示 up to date，但实际符号包含已删除文件、旧行号与漏收的 Xiaomi 适配器；显式 sync 更新69个文件，修复后再次 sync。后续定位若与源码矛盾，应同步索引再判断。

后续实施顺序建议：产物归属 → 截断响应 → 并发记账/熔断 → 本地冷启动 → 验证环境与文档 → 模块拆分。前四项先各自形成可验证改动，不混在一次大重构里。
