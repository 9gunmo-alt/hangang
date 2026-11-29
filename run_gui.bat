@echo off
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"
:loop
echo [run_gui] starting bot...
python scraper\app_gui.py
set CODE=%errorlevel%
if "%CODE%"=="0" goto end
echo.
echo [run_gui] bot stopped unexpectedly (code %CODE%). restarting in 10 seconds... (close this window to stop)
timeout /t 10 /nobreak >nul
goto loop
:end
echo.
echo [run_gui] bot closed.
pause
