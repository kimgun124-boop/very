@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist bot_config.json goto noset
set "PY=python"
python -c "import sys;sys.exit(sys.version_info<(3,9))" >nul 2>&1 || set "PY=%LocalAppData%\Programs\Python\Python312\python.exe"
findstr /C:"--show" kakao_bot.py >nul 2>&1 && goto menu
echo 시험 기능을 받는 중이에요...
"%PY%" -c "import urllib.request as u,json;s=json.load(u.urlopen('https://api.github.com/repos/kimgun124-boop/very/commits/main'))['sha'];b='https://raw.githubusercontent.com/kimgun124-boop/very/'+s+'/';d={n.split('/')[-1]:u.urlopen(b+n).read() for n in ('ports.py','kakao_sender/kakao_bot.py','kakao_sender/kakao_send.py','kakao_sender/chatlog.py','kakao_sender/ask.py')};[open(n,'wb').write(x) for n,x in d.items()]" || goto bad
:menu
echo.
echo 어떤 사진을 지금 보내 볼까요? 방에 실제로 올라가요.
echo   1. 당일장 요약 (일당백very)
echo   2. 섹터 단계표 (일당백very)
echo   3. 1번과 2번 모두
echo   4. 신고가 보드 사진 묶음 (시황 및 정보 전달 카톡방)
echo   5. 그만두기
choice /C 12345 /N /M "번호를 누르세요: "
if errorlevel 5 exit /b 0
set "K=day"
if errorlevel 2 set "K=wave"
if errorlevel 3 set "K=day wave"
if errorlevel 4 set "K=board"
echo.
echo 끝날 때까지 마우스와 키보드를 건드리지 마세요.
"%PY%" kakao_bot.py --show %K%
goto menu
:noset
echo 봇 설정이 아직 없어요. 이 파일을 카톡봇 폴더에 넣고, 봇_설치.bat을 먼저 끝내 주세요.
pause
exit /b 1
:bad
echo.
echo 받지 못했어요. 인터넷을 확인하고 위 글을 Claude에게 보여 주세요.
pause
exit /b 1
