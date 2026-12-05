@echo off
chcp 65001 >nul
setlocal

set "ROOT=%~dp0"
set "OUT=D:\projects\安装包构建\BatchOCR-v2026.12.05"
set "PY=%ROOT%venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"

echo ============================================
echo   批量OCR处理系统 - 打包工具
echo ============================================
echo   解释器: %PY%
echo   输出:   %OUT%\dist\BatchOCR
echo.

"%PY%" -m PyInstaller --version >nul 2>&1
if errorlevel 1 (
    echo [X] 当前解释器未安装 PyInstaller，请先运行：
    echo     "%PY%" -m pip install pyinstaller
    exit /b 1
)

if not exist "%OUT%" mkdir "%OUT%"

echo [*] 开始打包...
"%PY%" -m PyInstaller "%ROOT%build.spec" --clean --noconfirm ^
    --distpath "%OUT%\dist" --workpath "%OUT%\build"

if errorlevel 1 (
    echo.
    echo [X] 打包失败！请检查上方错误信息。
    exit /b 1
)

echo.
echo ============================================
echo   打包完成
echo   GUI: %OUT%\dist\BatchOCR\BatchOCR.exe
echo   CLI: %OUT%\dist\BatchOCR\BatchOCR_CLI.exe
echo ============================================
echo.
echo 运行说明：
echo   1. 双击 BatchOCR.exe 启动界面
echo   2. 首次运行会在 EXE 同目录生成 config.yaml / model_cards.json / .env.example
echo   3. 把 Key 填进 EXE 同目录的 .env（不会随包发布）
echo   4. 本地引擎需另放 vendor\ 到 EXE 同目录
echo.
endlocal
