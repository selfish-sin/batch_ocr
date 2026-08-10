# 全项目可运行性排障设计

## Scope And Baseline

本次在现有单体结构内修复，不迁移目录、不引入未来 Web 分层。运行数据流保持：

```text
start*.bat / gui.py / main.py
        -> scan_directory
        -> PDF text layer OR OCREngineRouter(GLM -> RapidOCR)
        -> Database (WAL + Lock)
        -> save_markdown_output
        -> GUI history / usage / logs
```

## Change Boundaries

### Entry Points And Packaging

- `start.bat` 只提供当前 CLI/GUI/依赖安装选项，不再构造旧 AI 参数。
- `start_gui.bat`、`run_gui_debug.bat`、`build.bat` 统一优先使用 `venv\Scripts\python.exe`，缺失时给出可操作错误。
- `build.spec` 仅收集当前实际 import 的模块和 `config.yaml`、`model_cards.json` 等必要数据，不引用已删除目录。

### OCR Data Contract

OCR router 的结果字典是主流程边界，当前字段保持：

```text
text, md_raw, confidence, words, engine,
fallback_from, fallback_reason, fallback_error_type, elapsed_sec
```

PDF worker 必须原样透传主流程需要的字段。文本层决策只读取 `force_ocr`；缓存决策只读取 `force`，两者互不替代。

### Configuration

- `ocr.preprocess.denoise` 传入 `preprocess_image()`，由 CLI 初始化后沿 `main -> run_workflow -> run_recognize` 单向传递。
- 删除无消费者的 `error_handling.report_failed_pages` 及对应死参数；失败页仍始终记录到页面状态、日志和用量信息。
- 其他配置通过测试建立“配置键 -> 读取点”映射。

### GUI And Network Tests

- GUI 命令构造继续集中于现有 `_build_cmd()` / `_run_process()`，测试只验证参数契约，不启动付费 OCR。
- 模型连接/模型列表使用当前已声明的 `requests`，统一 URL 拼接、超时、HTTP 分类与脱敏错误；不重新引入仅为测试连接而存在的 `openai` SDK。
- Tkinter 测试使用实际 `TkinterDnD.Tk()`，避免普通 `tk.Tk()` 造成假失败。

### Database

- 不做 schema 破坏性变更。
- 现有 `_exec()` 保持单条 SQL 的锁保护；批量写若需调整，增加同层锁保护 helper，不绕过 Database 边界。
- 测试使用临时数据库验证 WAL、迁移幂等、线程写和缓存读取。

## Compatibility

- 现有 `batch_ocr.db` schema 与 Markdown 输出目录保持不变。
- 现有 `model_cards.json` 槽位/卡片结构保持兼容，不打印或写入真实 key。
- CLI 保留当前参数：`--input`、`--output`、`--workers`、`--force`、`--force-ocr`、`--formats md`、`--stages recognize,output`。
- 修复 `--force` 行为后，可复制 PDF 会重新抽取文本层；需要硬 OCR 的调用方必须显式传 `--force-ocr`，这与参数文案一致。

## Testing Strategy

- 单元：fake DB/fake OCR/mock HTTP，验证分支和结果契约。
- 集成：临时目录 + SQLite + 合成图片/PDF + RapidOCR，验证离线全链路。
- GUI：构造真实 root、检查命令和关键 widget 状态，不进入长期 mainloop。
- 构建：先静态校验 spec 引用，再在 PyInstaller 可用时生成产物并执行 `--help`。

## Risk And Rollback

- 风险最高的是 OCR 元数据与缓存分流，均先加失败测试再修改。
- 文档和启动脚本只按当前源码能力收敛，不删除实际仍被调用的模块。
- 用户已有压缩包备份；本任务不使用 Git 回滚。若某项修改导致回归，按文件级补丁撤销本任务对应块，不触碰其他用户改动。
