@echo off
REM Start the floating console. Double-click this file if the panel disappears.
REM Kept ASCII-only on purpose: cmd.exe reads .bat as GBK, and UTF-8
REM Chinese comments break the parser.
setlocal
set PY=C:\Users\ch\AppData\Local\Programs\Python\Python311\pythonw.exe
if not exist "%PY%" (
  echo Python 3.11 not found: %PY%
  pause
  exit /b 1
)
start "" "%PY%" "%~dp0tools\console.py"
endlocal
