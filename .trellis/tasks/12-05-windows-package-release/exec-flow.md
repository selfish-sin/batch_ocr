# ExecFlow — Windows 打包与 GitHub 发布（L 级）

| 阶段 | 输入 | 输出 | 验证命令/检查 | 完成定义 |
|---|---|---|---|---|
| P0 备份与阻塞确认 | 用户本机 `.env`/配置/模型卡/DB/历史；沙箱与 gh 认证状态 | `迁移前备份_<时间戳>/` + SHA-256 清单；阻塞记录 | 手工核对备份文件存在；`gh auth status`；目录写探针（授权后） | 备份完成且无覆盖；未授权前不写工作区外目录 |
| P1 运行时路径适配 | `prd.md`/`design.md`/现有路径读取点 | `core/runtime_paths.py` + 调用方改造 + 测试 | `python -m pytest tests/generation tests/test_engine_lanes.py -q` | 源码态测试全绿；冻结态路径分叉有测试 |
| P2 构建配置 | 现有 `build.spec`/`build.bat`/`.gitignore` | 跟踪版 spec、双入口、明确解释器与输出路径 | `git diff --stat`；spec 静态引用逐一存在；`pip show pyinstaller` | spec 无失效引用；build.bat 不再依赖 PATH 随机解释器 |
| P3 构建与冒烟 | PyInstaller + 授权输出目录 | `BatchOCR.exe`/`BatchOCR_CLI.exe`/发布 zip | `BatchOCR_CLI.exe --help`；GUI 启动探针；zip 内容清单 + 密钥扫描 | EXE 可运行；用户原 Key 文件保留；zip 不含 `.env`/Key/vendor |
| P4 GitHub 发布 | 本地 `master` 46 commits + 发布 zip | `origin/master` 更新 + Release + 资产 | `git push origin master`；`git ls-remote`；Release URL/资产检查 | 普通 push 成功；Release 资产可下载；无 force push |
| P5 收尾 | 全部阶段结果 | 归档记录 + CONTEXT/spec 同步 | `scripts/verify.ps1`；`git status --short` | VERIFY OK；工作树干净；未提交密钥 |

## 阶段结果文件

每阶段结束后在本目录写 `P<n>-result.md`，记录：命令、退出码、关键输出、未验证项、回滚点。失败必须写明已做/未做边界；同根因失败 2 次换策略。

## 硬门禁

- 未备份用户原始信息，不进入 P1。
- 沙箱未授权，不写 `D:\projects\安装包构建`。
- `gh` 认证未恢复或未确认替代通道，不进入 P4。
- Release 资产含 `.env`/明文 Key/vendor 模型，立即停止发布。
