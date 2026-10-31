# 清理与删除策略（Cleanup & Deletion Policy）

> 判定「什么可以删」的统一口径。任何 agent 做目录清理、清理临时文件、归档旧产物时必须先读这份。
> 配套扫描器：`scripts/cleanup_scan.py`（**只报告，不删除**）。

---

## 0. 核心原则

**判定靠证据，不靠命名。**

文件名和目录名会骗人。同一个词在不同位置可能是正式产物，也可能是垃圾：

| 路径 | 看起来 | 实际 |
|------|--------|------|
| `output/structure_cache/` | 像缓存 | 正式 LLM 结构缓存，`core/generation/pipeline.py` 依赖 |
| `output/usage/` | 像临时 | 资源消耗记账报告，`main.py` 写出 |
| `output/assets/` | 与根 `assets/` 同名 | 正式图片共享库，`main.py` / `core/output_identity.py` 依赖 |
| 根 `assets/` | 与上面同名 | **9-16 UI 图标改造遗留空壳，代码零引用，可删** |
| `.zcode/tmp/` | 纯临时区 | 混着 **3 个已入库脚本**，按目录整体删会丢版本 |
| `vendor/` 6.3GB | 体积最大最像垃圾 | **模型权重与推理运行时**，删了要重新下载 |
| `_jobs/` | 未入库的野目录 | 7-07 质量审计明确「保留用户状态」 |

结论：**先查证归属，再决定删不删；查不出来就归入「需确认」，问用户。**

---

## 1. 三级分类

删除前先给每个候选定级：

### A 级 · 可删（机器可自行判定）
- Python 缓存：`__pycache__/`、`*.pyc`、`*.pyo`、`.pytest_cache/`
- 未入库的一次性调试脚本、patch、临时日志（`.zcode/tmp/` 下**未被 git 跟踪**的）
- 明确过期且已停用的中间产物（如 `output/regression/`、`output/k3/` 这类有 `--out` 参数可重新生成的测试输出）

### B 级 · 需确认（拿不准就问用户，不自决）
- 空目录 / 空文件（**空 ≠ 无用**，`_jobs/` 有内容但被定为保留，`assets/` 空但确属遗留——内容量不是判据）
- 带下划线前缀的历史备份（`_backup_*`、`_bench_*`）——可能是用户想回查的旧产物
- 名字像正式产物但代码里查不到引用的目录（可能已废弃，也可能是路径由配置拼出来的）
- `.lock` / `.db` 这类**运行期状态文件**（要先确认没有进程在用）

### C 级 · 禁删（有明确依据，直接排除）
- **任何被 git 跟踪的文件**——哪怕它躺在 `.zcode/tmp/` 这种"临时区"里（入库即资产，删了丢版本）
- `vendor/`、`venv/`、`.git/`、`.codegraph/` ——依赖与索引，重建成本高
- `output/` 下的正式产物目录：`markdown/`、`epub/`、`txt/`、`usage/`、`assets/`、`structure_cache/`、`.output-ownership/`、`logs/`、`batch_ocr.db`
- `_jobs/`、`tools/`、`docs/`、`.trellis/` ——用户状态与知识资产
- `.env` 等含密钥的文件

---

## 2. 四道闸门（删除前必须全过）

任何一道不过，降级为 B 级交给用户：

1. **跟踪闸** — `git ls-files <path>` 命中即 C 级，无条件保留。
   特别注意：**必须逐文件查**，不能按目录整体判断（`.zcode/tmp/k3_run.py` 已入库但同目录兄弟文件都没入库）。

2. **引用闸** — 用 grep / codegraph 搜代码里有没有引用。**搜不到 ≠ 没用**：
   - 路径可能由配置拼接（如 `main.py:397` 的 `os.path.join(output_dir, "assets")`）
   - 目录可能整个由参数决定（如 `scripts/regress_v2.py --out`）
   - 搜到引用还要看**是不是同一个路径**（`output/assets` ≠ 根 `assets`）

3. **活跃闸** — 删之前确认没有进程正在用：
   - 检查运行中的 python / pythonw 进程及其启动时间
   - 看文件 mtime：**今天被改过的多半是活的**，历史时间戳的才是残留
   - GUI 常驻项目尤其危险（本项目 GUI 进程 + 持续写 `output/` 是常态）

4. **可恢复闸** — **只走可恢复删除**（移入回收站），绝不永久删除。删完必须能核验：
   - `git diff --diff-filter=D HEAD` 为空 = 没有入库文件被误删
   - 核心模块能正常 import
   - 产物目录数量符合预期（没有异常减少）

---

## 3. 反模式清单

以下是实际踩到或刻意避开的坑，**每次清理前对照一遍**：

| 反模式 | 后果 | 正确做法 |
|--------|------|----------|
| 按目录名整体删除 | `.zcode/tmp` 里 3 个已入库脚本被误删，丢版本记录 | 逐文件查 git 跟踪状态 |
| 按体积大小删"最大的" | `vendor/` 6.3GB 是模型权重，删了要重下 | 先查引用和 `.gitignore` 里的重建说明 |
| 按"看起来是缓存"删 | `output/structure_cache`、`output/usage` 是正式产物 | 搜代码引用确认 |
| 空目录一律删 | 内容量不是判据，可能是被显式保留的目录 | 空目录归 B 级，问用户 |
| 不看进程就删 `output/` | GUI 正在跑，删掉活跃任务的 lock 和中间产物 | 先查进程 + mtime |
| 同名目录混淆 | 根 `assets`（空壳）vs `output/assets`（共享图片库） | 核对完整路径，不看 basename |
| 永久删除 | 无法挽回 | 走可恢复删除通道 |
| 用 `Test-Path` 核验中文名文件 | PowerShell 对 Git 八进制转义路径报「非法字符」，误判为文件丢失 | 用 `git -c core.quotepath=false ls-files`，或 `Test-Path -LiteralPath` |

---

## 4. 落地方式

### 扫描（默认动作）
```powershell
.\venv\Scripts\python.exe scripts\cleanup_scan.py
```
输出按 A/B/C 三级分组的清单 + 汇总。**该脚本只读不写，不删任何东西。**

### 删除
1. 扫描出 A 级候选
2. B 级 / C 级**列出来问用户**，不自决
3. 用户确认后用可恢复删除通道批量执行：
   ```powershell
   & "C:\Users\21886\.minimax\bin\mavis-trash.cmd" -- <路径1> <路径2> ...
   ```
4. 执行后跑四道闸门第 4 条核验

### 不做的事
- **不做定时自动删除**。本项目的 `output/` 是用户产物区，自动清理等于替用户决定丢什么，风险不对称。
- **不扩大范围**。用户说清根目录就只清根目录，子目录要单独确认。

---

## 5. 与其他规范的关系

- 目录结构与文件命名 → `directory-structure.md`
- 产物归属与输出边界（什么该落在 `output/` 下） → `runtime-regression-contracts.md`
- 改动前后的状态核对 → `CONTEXT.md`