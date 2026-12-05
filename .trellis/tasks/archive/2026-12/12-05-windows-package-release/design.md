# Design — Windows 打包与 GitHub 发布

## 1. 架构与边界

本任务分三层：

```text
源码运行时路径适配  →  PyInstaller spec/构建脚本  →  GitHub push + Release
```

只改打包相关路径与构建配置，不改 OCR/生成业务规则。用户数据（`.env`、配置、模型卡）与只读包内资源分离。

**开发版隔离（2026-12-05 用户明确要求）。** 开发版 `D:\projects\batch_ocr` 是日常运行版本，打包过程不得移动、删除、减少其中任何内容，也不得把它当作构建工作目录。打包按现有 `MediaSense-v1.3.0` 的标准，在 `D:\projects\安装包构建\BatchOCR-v2026.12.05\` 建独立项目文件夹：

```text
D:\projects\安装包构建\
  MediaSense-v1.3.0\                 # 已有项目，保持原样
  BatchOCR-v2026.12.05\              # 本项目独立文件夹
    src\                             # 源码副本（不含 .env/output/vendor）
    output\assets\fonts\             # 构建资源（封面字体）
    tools\epubcheck\...              # 构建资源（jar）
    build\                           # PyInstaller 工作目录
    dist\BatchOCR\                   # 构建产物
    迁移前备份_<时间戳>\              # 用户数据备份（不进 zip）
    BatchOCR-v2026.12.05.zip         # 发布包（顶层即项目文件夹）
```

构建只读开发版源码/资源，产物全部落在独立项目文件夹；开发版 `.env`/配置/历史/DB 前后做 SHA-256 核对。

**硬约束：原始信息不丢、不重输。** 任何构建/初始化前先把 `.env`、`config.yaml`、`model_cards.json`、`.gui_history.json`、`output/batch_ocr.db*` 备份到 `D:\projects\安装包构建\BatchOCR-v2026.12.05\迁移前备份_<时间戳>\`，备份不进 Git/Release，并记录 SHA-256。冻结态只读包内默认模板，绝不覆盖同目录已有用户文件；用户原 `.env` 中的 Key 继续生效，Release 包只带 `.env.example`。

## 2. 运行时路径契约

新增 `core/runtime_paths.py`：

- `is_frozen() -> bool`：`getattr(sys, "frozen", False)`。
- `resource_root() -> Path`：冻结态返回 `Path(sys._MEIPASS)`，源码态返回项目根。用于 prompts、图标、默认配置模板、epubcheck jar。
- `writable_root() -> Path`：冻结态返回 `Path(sys.executable).resolve().parent`，源码态返回项目根。用于 `.env`、`config.yaml`、`model_cards.json`、`output/`。

改造点：

- `main._load_config()`：`cfg_path = writable_root() / "config.yaml"`。
- `core.env_loader.load_env()`：缺省 `writable_root() / ".env"`。
- `gui.ENV_FILE` 及 `_env_value()` / `_write_env()` / `_open_env_file()` 等所有 `.env` 直读点：统一走 `writable_root() / ".env"`（保留 `ENV_FILE` 常量供测试 monkeypatch）。
- `core.generation.providers.PROJECT_ROOT` / `load_struct_layers()`：模型卡从 `writable_root() / "model_cards.json"` 读；缓存等仍按原规则。
- `core.epub_validator._PROJECT_ROOT`：jar 从 `resource_root() / tools/epubcheck/...` 找，避免要求用户把 jar 放到 EXE 旁边。
- 首次运行：`ensure_runtime_files()` 从 `resource_root()` 复制默认 `config.yaml`、`model_cards.json`、`.env.example` 到 `writable_root()`，已存在则跳过；不复制 `.env` 真实文件。

兼容：源码态 `resource_root() == writable_root()`，所有既有测试口径不变；冻结态才分叉。

## 3. PyInstaller 配置

`build.spec` 重写并纳入 Git（`.gitignore` 增加 `!build.spec`）：

- 入口：GUI `gui.py`（`console=False`，图标 `QQ_1783700246356_256x256.ico`）；CLI `main.py`（`console=True`，名 `BatchOCR_CLI.exe`）。若同一 Analysis 双 EXE 不稳定，则拆两个 Analysis，优先保证可构建。
- `datas`：
  - `config.yaml` → `.`（默认模板）
  - `model_cards.json` → `.`
  - `.env.example` → `.`
  - `prompts/` → `prompts/`
  - `tools/epubcheck/epubcheck.jar` 或 `tools/epubcheck/epubcheck-5.3.0/epubcheck.jar` → `tools/epubcheck/...`（存在才加入）
- `hiddenimports`：按当前代码实际模块列（database / router / adapters / generation / render / Gui 依赖），移除已删除模块。
- `excludes`：保留 `torch/tensorflow/matplotlib/pandas/cv2` 等大包排除，但不得误排除 `rapidocr_onnxruntime` / `onnxruntime`。
- `build.bat`：调用 `scripts/package_release.py`，由脚本复制源码到 `BatchOCR-v2026.12.05\src` 后再构建；禁止直接在开发版目录执行 PyInstaller。无 PyInstaller 时提示安装命令，不自动在 PATH 上乱装。

## 4. 构建产物与发布包

- 构建目录：`D:\projects\安装包构建\BatchOCR-v2026.12.05`；工作子目录 `build/`、`dist/`。
- 发布 zip：`BatchOCR-v2026.12.05.zip`，**顶层为 `BatchOCR-v2026.12.05\` 文件夹**，包含：
  - `BatchOCR.exe`（GUI）
  - `BatchOCR_CLI.exe`（CLI）
  - `config.yaml`、`model_cards.json`、`.env.example`
  - `README-运行说明.txt`（简短说明：首次运行生成配置、填 .env、本地引擎需 vendor 另配）
  - `prompts/`（若运行时需要）
- 不包含：`.env`、`.env.bak*`、`vendor/`、`output/`、`_jobs/`、`.gui_history.json`、`*.db`、测试缓存。

## 5. GitHub 发布流程

1. 确认 `git status` 干净、无密钥明文。
2. `git push origin master`（普通 push，禁 force）。
3. 创建标签 `v2026.12.05`（若已存在则改用 `v2026.12.05-1`）。
4. `gh release create <tag> <zip> --title "2026-12-05 Windows 程序包" --notes ...`。
5. 校验远端：`git ls-remote origin refs/heads/master` 与本地 HEAD 一致；Release 资产列表可见。

认证：`gh auth status` 当前 token 无效；发布前请用户运行 `gh auth refresh -h github.com`，或明确授权使用 GitHub MCP/其它可用凭据。

## 6. 验证与回滚

- 构建前：`python -m pytest tests/generation tests/test_engine_lanes.py tests/test_output_readability.py -q`，再 `scripts/verify.ps1`。
- 构建后：`BatchOCR_CLI.exe --help`；`BatchOCR.exe` 启动冒烟（若 GUI 自动化不可用，记录人工项）。
- 密钥检查：`git diff` 与 zip 内容均不得匹配 `sk-[A-Za-z0-9_-]{10,}`；`model_cards.json` 的 `api_key` 全为空。
- 回滚：路径适配/spec 改动可 revert commit；push 后不能静默回滚远端，只能新 commit 或删除错误 Release，需用户确认。

## 7. 风险

- PyInstaller 安装需要网络；沙箱可能阻断。
- 目标构建目录在工作区外；沙箱开启时无法写入，需用户关闭沙箱后再重整/重建。
- onefile 打包 rapidocr/onnxruntime 体积大、首次启动慢；若超过合理时间，改用 onedir 目录版 zip。
- 本地 Xiaomi OCR 依赖 `vendor/` 和模型，不随包发布，必须在运行说明中写清。
