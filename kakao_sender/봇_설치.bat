@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo [준비] 필요한 부품 설치
python -m pip install --user --quiet pywin32 pillow requests cryptography || goto bad
schtasks /End /TN ValueChainBoard_KakaoBot >nul 2>&1
python kakao_bot.py --setup || goto bad
python kakao_bot.py --check || goto bad
python kakao_send.py --install || goto bad
python kakao_bot.py --install || goto bad
echo.
echo 다 됐어요. 카톡방에 "봇 도움말" 이라고 적어 보세요.
pause
exit /b 0
:bad
echo.
echo 중간에 멈췄어요. 위 글이나 kakao_bot.log 를 Claude에게 보여 주세요.
pause
