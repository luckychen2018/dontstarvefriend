@echo off
REM Start the Go shell (process supervisor + web panel) and open the panel.
REM ASCII only: cmd.exe reads .bat as GBK, UTF-8 Chinese breaks the parser.
setlocal
cd /d "%~dp0"

if not exist "ai-shell.exe" (
  echo ai-shell.exe not found.
  echo Build it first:  cd supervisor ^&^& go build -o ..\ai-shell.exe .
  pause
  exit /b 1
)

REM Already running? Just open the panel.
powershell -NoProfile -Command "if (Get-NetTCPConnection -LocalPort 8080 -State Listen -ErrorAction SilentlyContinue) { exit 0 } else { exit 1 }"
if %errorlevel%==0 (
  start "" "http://127.0.0.1:8080"
  exit /b 0
)

start "AI shell" /min "ai-shell.exe"
timeout /t 2 /nobreak >nul
start "" "http://127.0.0.1:8080"
endlocal
