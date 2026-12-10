@echo off
setlocal
cd /d "%~dp0"

curl -fsS http://127.0.0.1:8000/health >nul 2>&1
if errorlevel 1 (
    echo Starting local Laya server...
    start "Laya typed-decisions" cmd /k ""%~dp0start_laya.cmd""
)

set /a attempts=0
:wait_for_laya
curl -fsS http://127.0.0.1:8000/health >nul 2>&1
if not errorlevel 1 goto laya_ready
set /a attempts+=1
if %attempts% geq 60 (
    echo Laya did not become ready. Check the Laya window.
    exit /b 1
)
"%SystemRoot%\System32\timeout.exe" /t 1 /nobreak >nul
goto wait_for_laya

:laya_ready
curl -fsS http://127.0.0.1:8080/api/state >nul 2>&1
if not errorlevel 1 (
    echo Dashboard already running at http://127.0.0.1:8080
    exit /b 0
)

echo Laya ready. Starting screener...
python main.py --web-dashboard
