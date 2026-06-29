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
set /p ai_mode="AI处理模式 [none/auto/proofread/translate] (默认none): "
if "%ai_mode%"=="" set ai_mode=none
echo.
python main.py --input "%input%" --ai %ai_mode%
pause
goto end

:gui
python gui.py
goto end

:install
echo 正在安装依赖...
pip install -r requirements.txt
echo 完成!
pause
goto end

:end
