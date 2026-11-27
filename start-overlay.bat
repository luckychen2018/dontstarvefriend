@echo off
REM Transparent overlay: draw boxes + labels over the running game window.
REM Double-click this, then alt-tab back to Don't Starve. Close the console
REM window (or press Ctrl+C in it) to quit; the mod sample interval is restored.
REM Kept ASCII-only on purpose: cmd.exe reads .bat as GBK, so UTF-8 Chinese
REM characters in here can break the parser.
setlocal
set PY=C:\Users\ch\AppData\Local\Programs\Python\Python311\python.exe
if not exist "%PY%" (
  echo Python 3.11 not found: %PY%
  pause
  exit /b 1
)
"%PY%" "%~dp0tools\overlay.py" --focus %*
echo.
echo overlay exited (code %errorlevel%)
pause
endlocal
