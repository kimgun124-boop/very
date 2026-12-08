@echo off
chcp 65001 >nul
cd /d "%~dp0"
python kakao_send.py --force
pause
