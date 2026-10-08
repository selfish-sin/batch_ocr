#Requires -Version 5.1
<#
    cuda_report.ps1 - batch_ocr 一键 CUDA / GPU 环境体检

    用途：装新模型、排查「GPU 没生效」、换机器时先跑这个，
          所有 CUDA 位置与状态一次看全，不用再全盘乱找。
    用法：powershell -NoProfile -ExecutionPolicy Bypass -File scripts\cuda_report.ps1

    配套文档：docs/CUDA_ENV.md
#>

$ErrorActionPreference = 'SilentlyContinue'

function Write-Section([string]$Title) {
    Write-Host ""
    Write-Host ('=' * 68) -ForegroundColor DarkGray
    Write-Host "  $Title" -ForegroundColor Cyan
    Write-Host ('=' * 68) -ForegroundColor DarkGray
}

function Write-Ok([string]$Msg)   { Write-Host "  [OK]   $Msg" -ForegroundColor Green }
function Write-Bad([string]$Msg)  { Write-Host "  [缺失] $Msg" -ForegroundColor Red }
function Write-Note([string]$Msg) { Write-Host "  $Msg" -ForegroundColor DarkGray }

# ---------------------------------------------------------------- 1. GPU
Write-Section "1) GPU / 驱动"

if (-not (Get-Command nvidia-smi -ErrorAction SilentlyContinue)) {
    Write-Bad "nvidia-smi 不在 PATH（C:\WINDOWS\system32\nvidia-smi.exe）"
} else {
    $gpu = & nvidia-smi --query-gpu=name,driver_version,memory.used,memory.total,utilization.gpu --format=csv,noheader 2>$null
    if ($gpu) {
        foreach ($line in $gpu) { Write-Host "  $line" }
    } else {
        Write-Bad "nvidia-smi 无输出（驱动异常或没有 N 卡）"
    }

    Write-Host ""
    Write-Host "  当前占用 GPU 的计算进程：" -ForegroundColor DarkGray
    $apps = & nvidia-smi --query-compute-apps=pid,process_name --format=csv,noheader 2>$null
    if ($apps) {
        foreach ($a in ($apps | Select-Object -First 15)) { Write-Host "    $a" -ForegroundColor DarkGray }
    } else {
        Write-Host "    (nvidia-smi 未报出计算进程；WDDM 下不总是可靠，显存增量更可信)" -ForegroundColor DarkGray
    }
}

# ------------------------------------------------- 2. 系统 CUDA Toolkit
Write-Section "2) 系统 CUDA Toolkit（仅源码编译/flash-attn 需要）"

Write-Host "  CUDA_PATH = '$env:CUDA_PATH'"
Write-Host "  CUDA_HOME = '$env:CUDA_HOME'"
$nvcc = (Get-Command nvcc -ErrorAction SilentlyContinue).Source
if ($nvcc) {
    Write-Ok "nvcc: $nvcc"
    & nvcc --version 2>$null | Select-Object -Last 2
} else {
    Write-Note "nvcc: 未安装 —— 正常，不影响 pip 预编译 wheel / llama.cpp 自带运行时"
}

# ------------------------------------------- 3. llama.cpp CUDA 后端
Write-Section "3) llama.cpp CUDA 后端（本地 VL 引擎 xiaomi-ocr 的算力来源）"

# 2026-09-30 起 llama.cpp 资产已收进项目 vendor/，不再散落 D:\tmp\hyocr15
$rt = Join-Path $PSScriptRoot '..\vendor\llamacpp'
$rt = (Resolve-Path $rt -ErrorAction SilentlyContinue).Path
if ($rt -and (Test-Path (Join-Path $rt 'llama-server.exe'))) {
    Write-Host "  目录: $rt"
    Write-Host ""

    $devices = & (Join-Path $rt 'llama-cli.exe') --list-devices 2>&1
    if ($devices -match 'CUDA0') {
        foreach ($d in $devices) { Write-Ok $d }
    } else {
        Write-Bad "llama.cpp 未报出 CUDA 设备 —— CUDA 后端没生效，会退化为 CPU"
        $devices | ForEach-Object { Write-Host "    $_" -ForegroundColor DarkGray }
    }

    Write-Host ""
    Write-Host "  CUDA 运行库完整性：" -ForegroundColor DarkGray
    foreach ($dll in @('ggml-cuda.dll','cudart64_12.dll','cublas64_12.dll','cublasLt64_12.dll')) {
        $f = Join-Path $rt $dll
        if (Test-Path $f) {
            Write-Ok ("{0}  ({1:N1} MB)" -f $dll, ((Get-Item $f).Length / 1MB))
        } else {
            Write-Bad "$dll （缺这个 = 会退化为 CPU 推理）"
        }
    }

    Write-Host ""
    Write-Host "  本地 VL 模型权重：" -ForegroundColor DarkGray
    $modelRoot = Join-Path $PSScriptRoot '..\vendor\models'
    if (Test-Path $modelRoot) {
        # 用 cmd 口径列举：本机 PowerShell 的 Get-ChildItem -Filter 对 *.gguf 枚举不稳，
        # 会静默漏掉已有模型目录（曾导致小米权重不显示）
        Get-ChildItem $modelRoot -Directory | ForEach-Object {
            $gguf = @(cmd /c "dir /b `"$($_.FullName)\*.gguf`" 2^>nul")
            if ($gguf.Count -gt 0) {
                $mb = 0
                foreach ($g in $gguf) {
                    $p = Join-Path $_.FullName $g
                    if (Test-Path $p) { $mb += (Get-Item $p).Length }
                }
                Write-Ok ("{0}  ({1} 个 gguf, {2} MB)" -f $_.Name, $gguf.Count, [math]::Round($mb / 1MB))
            } else {
                Write-Note ("{0}  （无 gguf 权重）" -f $_.Name)
            }
        }
    } else {
        Write-Bad "未找到 vendor\models"
    }
} else {
    Write-Bad "未找到 vendor\llamacpp\llama-server.exe —— xiaomi-ocr 引擎会不可用"
}

# ------------------------------------ 4. Python 解释器 × CUDA 状态
Write-Section "4) Python 解释器 x CUDA 状态"

# PowerShell 5.1 传多行 -c 参数会坏掉，所以先落一个临时 .py 再执行
$probeFile = Join-Path $env:TEMP 'cuda_report_probe.py'
@'
import sys

print("   python", sys.version.split()[0])

for name in ("torch", "onnxruntime", "paddle"):
    try:
        m = __import__(name)
    except Exception:
        print("   %s: not installed" % name)
        continue

    if name == "torch":
        print("   torch", m.__version__, "| cuda_build", m.version.cuda,
              "| available", m.cuda.is_available())
    elif name == "onnxruntime":
        print("   onnxruntime", m.__version__, "| providers", m.get_available_providers())
    else:
        print("   paddle", m.__version__, "| compiled_with_cuda", m.is_compiled_with_cuda())
'@ | Set-Content -Path $probeFile -Encoding UTF8

$interpreters = [ordered]@{
    '项目 GUI 解释器 (start.vbs 用这个)'                        = 'D:\projects\batch_ocr\venv\Scripts\python.exe'
    'PaddleOCR worker 解释器 (paddleocr.client_python)'         = 'D:\path\python.exe'
    'MinerU venv (独立软件的运行时, 勿删)'                       = 'D:\Games\MinerU\.venv\Scripts\python.exe'
    'hyocr15 实验 venv (hunyuan 已退役, 仅 transformers 新架构实验时用)' = 'D:\tmp\hyocr15\.venv\Scripts\python.exe'
}

foreach ($label in $interpreters.Keys) {
    $py = $interpreters[$label]
    Write-Host ""
    Write-Host "  -- $label" -ForegroundColor Yellow
    Write-Host "     $py" -ForegroundColor DarkGray
    if (-not (Test-Path $py)) {
        Write-Bad "解释器不存在"
        continue
    }
    & $py $probeFile 2>$null
}

Remove-Item $probeFile -Force -ErrorAction SilentlyContinue

# --------------------------------- 5. 全盘 CUDA 运行时目录扫描
Write-Section "5) 含 CUDA 运行时的目录（自动扫描，depth<=6）"

$roots = @('D:\tmp', 'D:\Games', 'D:\path',
           'C:\Program Files',
           (Join-Path $env:LOCALAPPDATA 'Programs'))

$pattern = '^(cudart64|cublas64|cublasLt64|cudnn64|ggml-cuda|onnxruntime_providers_cuda|onnxruntime_providers_tensorrt)'
$dirs = New-Object System.Collections.Generic.HashSet[string]

foreach ($root in $roots) {
    if (-not (Test-Path $root)) { continue }
    Get-ChildItem $root -Recurse -Depth 6 -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -match $pattern } |
        ForEach-Object { [void]$dirs.Add($_.DirectoryName) }
}

if ($dirs.Count -eq 0) {
    Write-Bad "未扫到任何 CUDA 运行时目录"
} else {
    foreach ($d in ($dirs | Sort-Object)) { Write-Host "  $d" }
    Write-Host ""
    Write-Note "说明：以上都是「各自带一份 CUDA 运行时」的消费者，本机没有系统级 CUDA Toolkit。"
}

# ------------------------------------------------- 6. 显存预算提示
Write-Section "6) 显存预算参考"

Write-Host "  hunyuan-ocr 常驻实测占用  ~2.1 GB"
Write-Host "  系统与其它应用常驻占用    ~1.7 GB"
Write-Host "  6 GB 卡实际可用给新模型   约 4.3 GB（两个 VLM 同时常驻会爆）"
Write-Host ""
Write-Note "结论判据：日志里搜不到 CUDA 不代表没上 GPU；请用显存增量或进程模块表判断。"
Write-Note "详见 docs/CUDA_ENV.md"
Write-Host ""
