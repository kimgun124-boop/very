@echo off
chcp 65001 >nul
schtasks /Delete /TN ValueChainBoard_KakaoSend /F
pause
