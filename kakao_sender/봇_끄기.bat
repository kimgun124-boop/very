@echo off
chcp 65001 >nul
schtasks /End /TN ValueChainBoard_KakaoBot
schtasks /Delete /TN ValueChainBoard_KakaoBot /F
pause
