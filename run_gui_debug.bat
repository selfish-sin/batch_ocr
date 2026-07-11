@echo off
cd /d %~dp0
python gui.py > gui_output.log 2>&1
pause
