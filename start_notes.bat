@echo off
rem 启动 notes-pan 主程序（无控制台窗口）
cd /d "%~dp0"
start "" pythonw -m notespan.app
