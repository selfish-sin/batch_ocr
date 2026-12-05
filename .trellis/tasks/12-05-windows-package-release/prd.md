# Windows 打包与 GitHub 发布

## Goal

把当前 `batch_ocr` 打成可在 Windows 本机运行的程序包，构建产物放到 `D:\projects\安装包构建`，把本地领先的 46 个提交推送到当前 GitHub 远端 `origin/master`，并创建 Release 上传安装包资产。

用户已明确：目标远端就是 `origin = https://github.com/selfish-sin/batch_ocr.git`；需要“源码 + Release 资产”；任务按 L 级；构建输出目录指定为 `D:\projects\安装包构建`。

## Background / Confirmed Facts

- Git：`master` 本地领先 `origin/master` 46 个提交；工作树当前只有本任务工件未提交，无其它源码改动。
- `build.bat` 存在并调用 `pyinstaller build.spec --clean --noconfirm`，声明输出 `dist\BatchOCR.exe`。
- `build.spec` 实际存在但被 `.gitignore:40 (*.spec)` 忽略，从未进 Git；内容过期：`datas` 引用已不存在的 `glossary` 目录，`hiddenimports` 含 `core.glm_ocr_adapter` / `core.ai_processor` / `core.quality` 等已删除模块，且只打包 `main.py`（CLI，console=True），没有 GUI 入口。
- 两个解释器（PATH `python`、`venv/Scripts/python.exe`）都没有安装 PyInstaller。
- `gh` CLI 已安装（2.96.0），但 `gh auth status` 显示 `selfish-sin` 的 keyring token 无效；发布前必须重新认证或改用可用的 GitHub 认证通道。
- 目标目录 `D:\projects\安装包构建` 位于当前工作区外，默认沙箱禁止写入；需用户在安全中心关闭沙箱/授权后才能直接构建到该目录。
- GUI 与 CLI 的运行时路径都假设源码目录：`gui.ENV_FILE`、`env_loader.load_env()`、`main._load_config()`、`providers.PROJECT_ROOT`。PyInstaller onefile 冻结后这些路径会落到临时解包目录 `_MEIPASS`，导致 `.env`/`config.yaml`/`model_cards.json` 不可持久化或编辑丢失。
- `.env` 和 `.env.bak*` 含真实 Key，已被 `.gitignore` 排除；任何打包资产和 Git 提交都不得包含它们。
- `vendor/`（llama.cpp/模型）和 `tools/epubcheck/` 体积大且被 Git 忽略；epubcheck 是已安装的项目内依赖，打包可包含 jar，但不包含真实 `.env`。

## Requirements

### R1 — 可重复构建配置

- 新建/修正 `build.spec` 并通过 `.gitignore` 例外纳入 Git；`build.bat` 必须明确使用项目 `venv` 的 Python/PyInstaller，不再依赖 PATH 中随机解释器。
- spec 静态引用必须全部存在：入口、hiddenimports、datas、icon；不得引用已删除的 `glossary`、`core.glm_ocr_adapter`、`core.ai_processor` 等。
- 至少产出一个 GUI EXE；若实现双入口，GUI EXE 无黑窗，CLI EXE 保留控制台。README/build 提示要与实际产物一致。
- 发布包应携带默认 `config.yaml`、`model_cards.json`、`.env.example`、`prompts/`、epubcheck jar（若可用）；绝不携带 `.env` / `.env.bak*` / `vendor/` 大模型。

### R2 — 冻结运行时路径

- 冻结态下用户可编辑文件（`.env`、`config.yaml`、`model_cards.json`）必须落在 EXE 同目录或明确的用户数据目录，不得落在 `_MEIPASS`。
- 只读资源（prompts、图标、epubcheck jar、默认配置模板）可从 `_MEIPASS` 读取。
- 首次运行若同目录缺默认配置，需用包内模板初始化；不得覆盖用户已有配置。
- 修改路径逻辑后，源码模式行为不变，现有测试不回归。

### R3 — 构建与产物验收

- 构建必须发生在 `D:\projects\安装包构建\BatchOCR-v2026.12.05\` 这个**独立项目文件夹**内，用源码副本构建；不得直接在开发版 `D:\projects\batch_ocr` 里产出 `build/`/`dist/`，也不得把产物散落在 `安装包构建` 根目录（现有 `MediaSense-v1.3.0` 就是标准示例）。
- 安装包 zip 的顶层必须是 `BatchOCR-v2026.12.05\` 项目文件夹，解压后是一个完整目录，不散落文件。
- EXE/zip 做冒烟：CLI `--help` 可运行；GUI 至少验证能启动到主窗口或直接记录无法在本环境验证的部分。
- 产物中不得出现明文 Key；`model_cards.json` 的 `api_key` 必须为空，`api_key_env` 指向 `.env`。
- 产物清单和构建命令写入任务工件。

### R3.5 — 开发版隔离（硬约束）

- 开发版 `D:\projects\batch_ocr` 是用户日常运行的那一份：**不移动、不删除、不减少任何内容**。
- 打包只允许在独立项目文件夹里复制源码副本进行；构建、清理、zip 打包都不得以开发版目录作为工作目录。
- 开发版里的 `.env`、`config.yaml`、`model_cards.json`、`.gui_history.json`、`output/`、`vendor/`、`_jobs/` 一律只读；打包前后用 SHA-256 核对未变化。
- 如打包支持代码必须进入开发版，只允许新增/修改源码文件，不允许删除或搬走任何既有文件；并在交付说明里列出改动文件。

### R4 — 原始信息保护（硬约束）

- 用户已明确：“原来的信息不要丢，不想重新全重输”。任何打包、路径迁移、首次运行初始化都不得让用户重填 API Key、模型卡、引擎配置或历史。
- 动手前先备份 `.env`、`config.yaml`、`model_cards.json`、`.gui_history.json`、`output/batch_ocr.db*` 到 `D:\projects\安装包构建\迁移前备份_<时间戳>\`；备份只增不改，不进 Git、不进 Release。
- 冻结态程序必须继续读取同目录已有的 `.env`/`config.yaml`/`model_cards.json`；包内默认配置只作为模板，已存在文件一律跳过，不覆盖、不重置、不删除。
- Release 资产不得包含 `.env`，但 EXE 所在目录必须允许用户放自己的 `.env`，启动时原 Key 继续生效。
- 不得删除或改写 `output/`、`_jobs/`、`.gui_history.json`、`vendor/`；构建、清理、zip 打包都只读这些用户资产。

### R5 — GitHub 发布

- 推送 `master` 的 46 个本地提交到 `origin/master`，不得 force push。
- 创建 Release 标签（建议 `v2026.12.05`）和 Release 说明，上传安装包资产（EXE 或 zip）。
- 发布前再次确认无 `.env` / Key / `vendor/` 模型 / `output/` 产物进入仓库或 Release。
- 未获用户明确批准不得 push；本任务用户已明确要求上传 GitHub，视为批准。

## Acceptance Criteria

- [x] `build.spec` 被 Git 跟踪（`.gitignore` 有例外），静态引用全部存在。
- [x] PyInstaller 构建成功，产物位于 `D:\projects\安装包构建\BatchOCR-v2026.12.05\` 独立项目文件夹内。
- [x] 安装包 zip 顶层为 `BatchOCR-v2026.12.05\` 文件夹；开发版目录未被移动、删除或减少内容。
- [x] CLI `--help` 冒烟通过；GUI 启动成功且崩溃日志为空。
- [x] 冻结态 `.env`/配置路径不指向 `_MEIPASS`；首次运行不覆盖已有配置。
- [x] Release zip/EXE 无明文 Key、无 `.env`、无 `vendor/` 大模型。
- [x] `origin/master` 收到本地 52 个提交，无 force push。
- [x] GitHub Release 创建成功且资产可下载：`v2026.12.05`（`BatchOCR-v2026.12.05.zip`）。
- [x] 迁移前备份存在且完成哈希核对；`.env`/`config.yaml`/`model_cards.json`/`.gui_history.json`/DB 未被覆盖或删除。
- [x] 冻结态 EXE 读取的是同目录已有 `.env`，用户无需重新输入 Key/模型配置。
- [x] `scripts/verify.ps1` 全量通过（快速门禁 VERIFY OK；全量 pytest `1253 passed, 75 subtests passed`）。
- [x] 工作树干净；不提交无关用户状态。

## Out of Scope

- 不做代码签名、MSI/NSIS 安装器、自动更新。
- 不把 `vendor/` 本地模型与 CUDA 运行时打进 exe；本地 Xiaomi OCR 仍需按 `docs/CUDA_ENV.md` 单独准备。
- 不修改 `.env` 中真实 Key，不把 Key 写入任何跟踪文件或 Release 资产。
- 不删除 `.codebuddy/`、`.trellis/`、`output/`、`vendor/`。
- 不移动、不删除、不减少开发版 `D:\projects\batch_ocr` 的任何既有内容；打包只用独立副本。
- 不修改业务功能；本轮打包路径修复只允许必要的运行时路径适配。

## Technical Notes

- 关键文件：`build.bat`、`build.spec`、`.gitignore`、`gui.py`、`main.py`、`core/env_loader.py`、`core/generation/providers.py`、`core/epub_validator.py`、`README.md`。
- 预估新 helper：`core/runtime_paths.py` 提供 `is_frozen()` / `resource_root()` / `writable_root()`，单点收敛冻结态路径。
- 发布通道：`gh release` 或 GitHub REST；`gh auth status` 当前失败，需用户重新认证。
- 回滚点：spec/路径修改独立 commit；push 前可撤销本地 release 准备，push 后只能发新 release 或手动删除资产。
