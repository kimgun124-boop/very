@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist bot_config.json (
  echo 이 파일을 카톡봇 폴더 안에 넣고 실행해 주세요.
  pause
  exit /b 1
)
set "PY=python"
python -c "import sys;sys.exit(sys.version_info<(3,9))" >nul 2>&1 || set "PY=%LocalAppData%\Programs\Python\Python312\python.exe"
schtasks /End /TN ValueChainBoard_KakaoBot >nul 2>&1
echo [1/3] 새 버전 받는 중
"%PY%" -m pip install --user --quiet numpy truststore
"%PY%" -c "import urllib.request as u,json;s=json.load(u.urlopen('https://api.github.com/repos/kimgun124-boop/very/commits/main'))['sha'];b='https://raw.githubusercontent.com/kimgun124-boop/very/'+s+'/';d={n.split('/')[-1]:u.urlopen(b+n).read() for n in ('ports.py','kakao_sender/kakao_bot.py','kakao_sender/kakao_send.py','kakao_sender/chatlog.py','kakao_sender/ask.py')};[open(n,'wb').write(x) for n,x in d.items()]" || goto bad
echo [2/3] 점검: 카톡방 창을 열어 두고 마우스를 잠깐 놔두세요
"%PY%" kakao_bot.py --check || goto bad
echo [3/3] 봇 켜기
schtasks /Query /TN ValueChainBoard_KakaoSend >nul 2>&1
if not errorlevel 1 "%PY%" kakao_send.py --install
"%PY%" kakao_bot.py --install || goto bad
echo.
echo 다 됐어요. 카톡방에 "봇 도움말" 이라고 적어 보세요.
pause
exit /b 0
:bad
echo.
echo 중간에 멈췄어요. 위 글을 Claude에게 보여 주세요.
pause
