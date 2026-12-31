@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist ports.py goto unzip
set "PY=python"
python -c "import sys;sys.exit(sys.version_info<(3,9))" >nul 2>&1 && goto parts
set "PY=%LocalAppData%\Programs\Python\Python312\python.exe"
if exist "%PY%" goto parts
echo [준비] 이 PC에 파이썬이 없어서 설치해요. 몇 분 걸려요.
winget install -e --id Python.Python.3.12 --source winget --accept-package-agreements --accept-source-agreements --override "/quiet InstallAllUsers=0 PrependPath=1"
if exist "%PY%" goto parts
goto nopy
:parts
echo [준비] 필요한 부품 설치
"%PY%" -m pip install --user --quiet pywin32 pillow requests cryptography numpy truststore || goto bad
schtasks /End /TN ValueChainBoard_KakaoBot >nul 2>&1
"%PY%" kakao_bot.py --setup || goto bad
echo.
echo 이제 카톡에서 "일당백very" 대화창을 열어 두세요.
echo 아무 키나 누른 뒤에는 끝날 때까지 마우스를 건드리지 마세요.
pause
"%PY%" kakao_bot.py --check || goto bad
echo.
echo 10시, 3시 사진을 "시황 및 정보 전달 카톡방"에 보내는 일도 이 PC에서 할까요?
echo 다른 PC에서 이미 보내고 있으면 두 번 올라가니 N 을 누르세요.
choice /C YN /M "Y=이 PC에서 보내기, N=안 함"
if errorlevel 2 goto bot
"%PY%" kakao_send.py --install || goto bad
:bot
"%PY%" kakao_bot.py --install || goto bad
echo.
echo 다 됐어요. 카톡방에 "봇 도움말" 이라고 적어 보세요.
pause
exit /b 0
:unzip
echo 압축을 먼저 풀어 주세요. zip 파일을 오른쪽 클릭해서 "압축 풀기"를 누르면 돼요.
pause
exit /b 1
:nopy
echo.
echo 파이썬을 자동으로 설치하지 못했어요. 지금 열리는 페이지에서 받아 설치해 주세요.
echo 설치 첫 화면에서 "Add python.exe to PATH" 를 꼭 체크하고, 끝나면 이 파일을 다시 실행하세요.
start https://www.python.org/downloads/windows/
pause
exit /b 1
:bad
echo.
echo 중간에 멈췄어요. 위 글이나 kakao_bot.log 를 Claude에게 보여 주세요.
pause
exit /b 1
