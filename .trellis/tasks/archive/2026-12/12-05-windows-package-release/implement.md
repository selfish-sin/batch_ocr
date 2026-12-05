# Implement — Windows 打包与 GitHub 发布

## 0. Start 前检查

- [x] 用户确认目标为当前 `origin`，需要源码 push + GitHub Release 资产，L 级。
- [x] 已确认 `master` 领先 `origin/master` 46 个提交。
- [x] 已确认 `build.spec` 存在但被 `.gitignore` 忽略且内容过期。
- [x] 已确认两个解释器均未安装 PyInstaller。
- [x] 已确认 `gh auth status` token 无效，发布前需重新认证。
- [x] 已确认目标目录 `D:\projects\安装包构建` 在工作区外，需用户关闭沙箱后写入。
- [x] 用户硬约束：原来的信息不能丢、不想重新全重输；`.env`/配置/模型卡/历史/DB 只迁移路径，不重置内容。

## 0.5 原始信息备份（先做，未备份不动手）

- [x] 在 `D:\projects\安装包构建\BatchOCR-v2026.12.05\迁移前备份_<时间戳>\` 备份 `.env`、`config.yaml`、`model_cards.json`、`.gui_history.json`、`output/batch_ocr.db*`；备份不进 Git、不进 Release。
- [x] 记录每个备份文件 SHA-256；构建/路径改造结束后再核对一次。

## 0.6 开发版隔离与独立项目文件夹（用户硬约束）

- [x] 开发版 `D:\projects\batch_ocr` 只读：不移动、不删除、不减少任何内容，不在其中生成 `build/`/`dist/`。
- [x] 在 `D:\projects\安装包构建\BatchOCR-v2026.12.05\` 建独立项目文件夹；源码副本放 `src\`，构建资源（字体、epubcheck）单独复制。
- [x] 产物只落 `BatchOCR-v2026.12.05\build`、`dist`、zip；不得散落在 `安装包构建` 根目录。
- [x] 发布 zip 顶层为 `BatchOCR-v2026.12.05\` 文件夹，解压即一个完整项目目录。
- [x] 开工前/收工后对开发版 `.env`、`config.yaml`、`model_cards.json`、`.gui_history.json`、DB 做 SHA-256 对比。

## 1. 运行时路径适配

- [x] 新增 `core/runtime_paths.py`：`is_frozen()` / `resource_root()` / `writable_root()` / `ensure_runtime_files()`；后者只在目标不存在时复制默认模板，已存在文件绝不覆盖。
- [x] 改 `main._load_config()` 读 `writable_root()/config.yaml`。
- [x] 改 `core/env_loader.load_env()` 缺省读 `writable_root()/.env`。
- [x] 改 `gui.py` 全部 `.env` 路径（含 `ENV_FILE`、`_env_value()`、`_write_env()`、打开 .env 入口）。
- [x] 改 `core.generation.providers` 的 `PROJECT_ROOT`/`load_struct_layers()` 使用 `writable_root()/model_cards.json`。
- [x] 改 `core.epub_validator` 从 `resource_root()` 找 jar。
- [x] 覆盖测试：源码态路径不变；模拟 frozen 时 writable/resource 分叉。

提交：`fix(packaging): 冻结态配置与 Key 路径改为可执行文件目录`

## 2. 构建配置

- [x] `.gitignore` 增加 `!build.spec` 例外。
- [x] 重写 `build.spec`：GUI/CLI 双入口、更新 hiddenimports/datas/icon、移除已删除引用。
- [x] 改 `build.bat`：调用 `scripts/package_release.py`，由脚本在 `BatchOCR-v2026.12.05\src` 副本内构建，输出到该项目的 `build/`、`dist/`。
- [x] 安装 PyInstaller 到 venv（需网络/权限）。
- [x] 构建源使用 `BatchOCR-v2026.12.05\src` 副本，不在开发版目录内构建。

提交：`feat(packaging): 重建 PyInstaller 配置与构建脚本`

## 3. 构建与冒烟

- [x] 构建 `BatchOCR.exe` 和 `BatchOCR_CLI.exe`。
- [x] 运行 `BatchOCR_CLI.exe --help`。
- [x] 运行 `BatchOCR.exe` 启动冒烟；若无人值守环境无法验证 GUI，写明人工项。
- [x] 检查产物 zip 内容无密钥、无 `.env`、无 `vendor/`、无数据库；zip 顶层为项目文件夹。
- [x] 核对 `.env`/`config.yaml`/`model_cards.json`/`.gui_history.json`/DB 的 SHA-256 与备份一致；确认用户无需重输 Key。
- [x] 核对开发版目录未被移动/删除/减少：`git status` 只含预期源码改动，用户资产哈希一致。
- [x] 写 `README-运行说明.txt`。

提交：`test(packaging): 验证 Windows EXE 产物与发布包内容`

## 4. GitHub 发布

- [x] 用户完成 `gh auth refresh -h github.com`（或确认替代认证通道）。
- [x] `git push origin master`（普通 push）。
- [x] 创建 Release `v2026.12.05`（冲突则 `-1`）并上传 zip。
- [x] `git ls-remote origin refs/heads/master` 校验远端 HEAD。
- [x] 记录 Release URL 与资产名。

提交：`chore(release): 推送源码并发布 Windows 程序包`

## 5. 验证结果

- 快速门禁：`scripts\verify.ps1 -Quick` → `VERIFY OK`（F821 通过、venv 依赖 OK、无混合行尾；全量 pytest 跳过）。
- 定向回归：`89 passed`（`test_runtime_paths` / `test_gui_card_keys` / `test_judge_tab` / `test_prompts` / `test_batch_parallel` / `test_epub_generator`）。
- 全量 pytest：`1253 passed, 75 subtests passed`（首次跑出现 1 个 Windows 锁文件瞬时 `PermissionError`，单测与全量复跑均通过）。
- 打包产物：`BatchOCR-v2026.12.05.zip`，186.6 MB，1346 files，顶层 `BatchOCR-v2026.12.05/`。
- Release：https://github.com/selfish-sin/batch_ocr/releases/tag/v2026.12.05，资产 `BatchOCR-v2026.12.05.zip`（195,616,793 bytes）。
- 开发版 `.env`/`config.yaml`/`model_cards.json`/`.gui_history.json`/DB 的 SHA-256 与备份一致。

## 6. 常用验证命令

```bash
python -m pytest tests -q --disable-warnings
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify.ps1
git status --short
git diff --stat
git diff | python -c "import sys,re; s=sys.stdin.read(); print('SECRET!' if re.search(r'sk-[A-Za-z0-9_-]{10,}', s) else 'no plaintext key')"
```

## 7. 失败处理

- 任一阶段失败留痕；如果必须中断，写 `[WIP-FAIL]` 记录已做/未做边界。
- 沙箱/认证属于用户侧阻塞，不尝试绕过；停在该点并给出明确操作指令。
- push 后不得 force push；Release 错误只能新建修正版或经用户确认删除。
