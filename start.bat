@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ============================================================
echo   批量OCR处理系统 v2.0
echo   https://github.com/local/batch_ocr
echo ============================================================
echo.
echo   [1] 命令行模式 (处理PDF/图片)
echo   [2] GUI图形界面
echo   [3] 安装依赖
echo   [0] 退出
echo.
set /p choice="请选择 [0-3]: "

if "%choice%"=="1" goto cli
if "%choice%"=="2" goto gui
if "%choice%"=="3" goto install
if "%choice%"=="0" goto end

:cli
echo.
set /p input="输入文件/文件夹路径: "
if "%input%"=="" set input=./input
echo.
echo   AI模式: [1] 自动(推荐) [2] 强制翻译 [3] 仅校订 [4] 无AI
set /p ai_choice="请选择 [1-4] (默认1): "
if "%ai_choice%"=="" set ai_choice=1
if "%ai_choice%"=="1" set ai_args=
if "%ai_choice%"=="2" set ai_args=--translate
if "%ai_choice%"=="3" set ai_args=
if "%ai_choice%"=="4" set ai_args=--noclean
echo.
venv\Scripts\python main.py --input "%input%" %ai_args%
pause
goto end

:gui
venv\Scripts\python gui.py
goto end

:install
echo 正在安装依赖...
venv\Scripts\pip install -r requirements.txt
echo 完成!
pause
goto end

:end
