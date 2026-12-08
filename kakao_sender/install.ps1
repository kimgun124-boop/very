# 신고가 보드 → 카톡방 자동 전송 설치 (평일 10:12, PC가 늦게 켜지면 켜지는 대로 한 번)
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
Write-Host "1/3 파이썬 확인"
$py = (Get-Command python -ErrorAction SilentlyContinue | Where-Object { $_.Source -notlike "*WindowsApps*" } | Select-Object -First 1).Source
if (-not $py) { Write-Host "파이썬이 없어요. https://www.python.org 에서 설치(Add to PATH 체크) 후 다시 실행하세요."; exit 1 }
$pyw = Join-Path (Split-Path $py) "pythonw.exe"
if (-not (Test-Path $pyw)) { $pyw = $py }
Write-Host "   $py"
Write-Host "2/3 필요한 부품 설치(pywin32, pillow)"
& $py -m pip install --user --quiet pywin32 pillow
Write-Host "3/3 작업 스케줄러 등록: 평일 10:12"
$a = New-ScheduledTaskAction -Execute $pyw -Argument "`"$here\kakao_send.py`"" -WorkingDirectory $here
$t = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At 10:12
$s = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 1) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName "ValueChainBoard_KakaoSend" -Action $a -Trigger $t -Settings $s -Force | Out-Null
Write-Host "등록 완료. 카톡방에 '연결 시험' 글을 한 줄 보내 볼게요..."
& $py "$here\kakao_send.py" --test
Write-Host "기록: $here\kakao_send.log"
