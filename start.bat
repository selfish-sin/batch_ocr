@echo off
chcp 65001 >nul
cd /d "%~dp0"

REM ── CLI 模式：需要控制台交互，走原 PowerShell 路径 ──
if /i "%~1"=="--cli" (
    powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1" %*
    goto :eof
)

REM ── GUI 模式（默认）：通过 wscript 启动 start.vbs，全程无黑窗口 ──
REM     vbs 用 pythonw.exe（无控制台）启动 GUI，同步等待 GUI 退出后结束
REM     推荐：直接双击 start.vbs 启动，连本 cmd 的短暂闪现都没有
wscript "%~dp0start.vbs"
