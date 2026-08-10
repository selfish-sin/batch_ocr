# ═══════════════════════════════════════════════════════════════
#   批量OCR处理系统 - 一键启动脚本
#   启动 GUI，同时自动拉起 MinerU 本地 OCR 服务
#   关闭 GUI 窗口时，所有子进程（含 MinerU）一起退出
# ═══════════════════════════════════════════════════════════════

# 参数：--cli  进入命令行模式（默认 GUI）
param(
    [switch]$cli
)

$ErrorActionPreference = "Stop"
$ProjectRoot = $PSScriptRoot

# ── 切换到项目目录 ──
Set-Location $ProjectRoot

# ── 检查 venv ──
$venvPython = Join-Path $ProjectRoot "venv\Scripts\python.exe"
if (-not (Test-Path $venvPython)) {
    Write-Host "[ERROR] venv 未找到: $venvPython" -ForegroundColor Red
    Write-Host "  请先运行: venv\Scripts\pip install -r requirements.txt"
    Read-Host "按回车退出"
    exit 1
}

if ($cli) {
    # ─── 命令行模式 ───
    Write-Host ""
    Write-Host "============================================================" -ForegroundColor Cyan
    Write-Host "  批量OCR处理系统 - 命令行模式" -ForegroundColor Cyan
    Write-Host "============================================================" -ForegroundColor Cyan
    Write-Host ""
    $inputPath = Read-Host "输入文件/文件夹路径 (默认 ./input)"
    if ([string]::IsNullOrWhiteSpace($inputPath)) { $inputPath = "./input" }

    Write-Host ""
    Write-Host "  AI模式: [1] 自动(推荐)  [2] 强制翻译  [3] 仅校订  [4] 无AI"
    $aiChoice = Read-Host "请选择 [1-4] (默认1)"
    if ([string]::IsNullOrWhiteSpace($aiChoice)) { $aiChoice = "1" }

    $aiArgs = switch ($aiChoice) {
        "1" { "" }
        "2" { "--translate" }
        "3" { "" }
        "4" { "--noclean" }
        default { "" }
    }

    Write-Host ""
    & $venvPython "main.py" --input $inputPath $aiArgs
    Read-Host "按回车退出"
    exit 0
}

# ─── GUI 模式（默认） ───
# MinerU 服务由 gui.py 自动启动和关闭（auto_start + WM_DELETE_WINDOW 协议）
# 这里只需启动 GUI，MinerU 的生命周期由 GUI 管理

Write-Host ""
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "  批量OCR处理系统 - 启动中..." -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host ""
Write-Host "  GUI 启动后，MinerU 本地 OCR 服务将自动启动" -ForegroundColor Gray
Write-Host "  关闭 GUI 窗口时，所有子进程（含 MinerU）将一起退出" -ForegroundColor Gray
Write-Host ""

# 启动 GUI（前台进程，关闭即退出）
& $venvPython "gui.py"

# GUI 退出后，保险清理可能残留的 mineru-api 进程
Write-Host ""
Write-Host "  GUI 已关闭，清理残留进程..." -ForegroundColor Gray
$mineruProcs = Get-Process -Name "mineru-api" -ErrorAction SilentlyContinue
if ($mineruProcs) {
    $mineruProcs | ForEach-Object {
        Write-Host "  终止残留进程: mineru-api (PID=$($_.Id))" -ForegroundColor Yellow
        Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue
    }
}

# 清理可能监听 8000 端口的残留进程
$portProcs = (netstat -ano | Select-String ":8000.*LISTENING" | ForEach-Object {
    ($_.Line -split '\s+')[-1]
} | Where-Object { $_ -match '^\d+$' } | Select-Object -Unique)
if ($portProcs) {
    foreach ($pid in $portProcs) {
        if ($pid -ne $PID) {
            Write-Host "  终止端口 8000 残留进程 (PID=$pid)" -ForegroundColor Yellow
            taskkill /F /T /PID $pid 2>$null
        }
    }
}

Write-Host "  清理完成。" -ForegroundColor Green
