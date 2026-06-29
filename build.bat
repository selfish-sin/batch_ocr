@echo off
chcp 65001 >nul
echo ============================================
echo   批量OCR处理系统 - 打包工具
echo ============================================
echo.

:: 检查PyInstaller
pip show pyinstaller >nul 2>&1
if errorlevel 1 (
    echo [!] PyInstaller未安装，正在安装...
    pip install pyinstaller
)

echo [*] 开始打包...
echo.

pyinstaller build.spec --clean --noconfirm

if errorlevel 1 (
    echo.
    echo [X] 打包失败！请检查错误信息。
    pause
    exit /b 1
)

echo.
echo ============================================
echo   打包完成！
echo   输出文件: dist\BatchOCR.exe
echo ============================================
echo.
echo 使用方法：
echo   1. 将 dist\BatchOCR.exe 复制到任意目录
echo   2. 确保同目录下有 glossary\default.yaml
echo   3. 双击运行或命令行运行：
echo      BatchOCR.exe --input ./pdfs --output ./result
echo.
pause
