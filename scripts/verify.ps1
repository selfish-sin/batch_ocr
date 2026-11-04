<#
.SYNOPSIS
  batch_ocr 一条命令验收入口（自用项目，只挡已经真实踩过的坑）。

.DESCRIPTION
  检查项与对应事故：
    - F821 未定义名       → 坑点 48（漏 self. 的类属性裸名拖住两天、重复扣额度）、坑点 41（改名漏改报告出口）
    - venv 关键 import    → 坑点 20（venv 缺 markdown 导致 EPUB 批量全挂）
    - 混合行尾            → 坑点 28（AI 工具写 LF，git diff 放大到几千行）
    - pytest 全量         → 项目现有回归契约

  解释器口径（本机实测）：PATH 上的 python = D:\path\python.exe，有 pytest/ruff；
  venv 有 GUI 全部依赖但没有 pytest。所以测试用 PATH 的 python，venv 只做
  import 冒烟，两者都显式打印，消除「到底用哪个解释器」的歧义。
  刻意不做：CI、全量 typecheck、覆盖率门槛、打包、pre-commit。

.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify.ps1
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify.ps1 -Quick
#>
param([switch]$Quick)

$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $PSScriptRoot
Push-Location $root

try {
    $failures = [System.Collections.Generic.List[string]]::new()
    $skipped = [System.Collections.Generic.List[string]]::new()

    Write-Host "项目根: $root" -ForegroundColor DarkGray
    Write-Host "测试解释器: $(python -c 'import sys; print(sys.executable)')" -ForegroundColor DarkGray
    Write-Host "GUI 解释器: $(& 'venv\Scripts\python.exe' -c 'import sys; print(sys.executable)')" -ForegroundColor DarkGray
    Write-Host ''

    # 1) F821：唯一设成阻断项的静态检查。F401 只报数量、不阻断（历史遗留 25 处）。
    Write-Host '==> F821 未定义名（阻断）' -ForegroundColor Cyan
    python -m ruff check --select F821 --output-format concise core gui.py main.py server.py scripts tests
    if ($LASTEXITCODE -ne 0) { $failures.Add('F821') }

    Write-Host '==> F401 未使用导入（仅提示）' -ForegroundColor DarkGray
    python -m ruff check --select F401 --statistics core gui.py main.py server.py scripts tests 2>&1 |
        Select-Object -First 6

    # 2) GUI 运行环境的依赖冒烟：GUI 从 venv 启动，OCR/出书就走这一套解释器。
    Write-Host '==> venv 关键依赖' -ForegroundColor Cyan
    & 'venv\Scripts\python.exe' -c "import markdown, fastapi, uvicorn, yaml, fitz; print('venv deps OK')"
    if ($LASTEXITCODE -ne 0) { $failures.Add('venv deps') }

    # 3) 行尾：git 自己会标 w/mixed；.gitattributes 已把口径随仓库固定下来。
    Write-Host '==> 混合行尾' -ForegroundColor Cyan
    $mixed = @(git ls-files --eol | Select-String 'w/mixed')
    if ($mixed.Count -gt 0) {
        Write-Host "发现 $($mixed.Count) 个混合行尾文件：" -ForegroundColor Yellow
        $mixed | Select-Object -First 10 | ForEach-Object { Write-Host "  $_" }
        $failures.Add('混合行尾')
    } else {
        Write-Host '无混合行尾'
    }

    # 4) 全量回归。-Quick 用于改一行就验证一轮的场景。
    if ($Quick) {
        $skipped.Add('pytest 全量（-Quick）')
    } else {
        Write-Host '==> pytest 全量' -ForegroundColor Cyan
        python -m pytest tests -q --disable-warnings
        if ($LASTEXITCODE -ne 0) { $failures.Add('pytest') }
    }

    Write-Host ''
    if ($skipped.Count) { Write-Host ("SKIP: " + ($skipped -join ', ')) -ForegroundColor Yellow }
    if ($failures.Count) {
        Write-Host ("VERIFY FAILED: " + ($failures -join ', ')) -ForegroundColor Red
        exit 1
    }
    Write-Host 'VERIFY OK' -ForegroundColor Green
    exit 0
} finally {
    Pop-Location
}
