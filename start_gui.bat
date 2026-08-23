@echo off
REM ⚠️ 调试专用：故意保留黑窗口（可看 python 报错）。
REM    日常使用请双击 start.vbs（桌面快捷方式「文档OCR处理大师」已指向它，全程无黑窗口）。
chcp 65001 >nul
cd /d "%~dp0"
python gui.py
pause
