@echo off
rem Cline Auto-Resume — start (pass --loop to auto-restart watcher if it exits)
cd /d "%~dp0"

rem install dependency if missing
py -3 -c "import uiautomation" 2>nul
if errorlevel 1 (
    echo installing dependency uiautomation...
    py -3 -m pip install --user uiautomation
)

if /I "%~1"=="--loop" (
    :keepalive
    py -3 cline_auto_continue.py --autostart --project Jobscraper-next
    timeout /t 10 /nobreak >nul
    goto keepalive
)

rem single launch without console window if possible (pyw); with console window if needed (py)
start "" pyw -3 cline_auto_continue.py --autostart --project Jobscraper-next
if errorlevel 1 py -3 cline_auto_continue.py --autostart --project Jobscraper-next
