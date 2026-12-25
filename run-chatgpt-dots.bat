@echo off
cd /d "%~dp0"
where pyw >nul 2>&1
if %errorlevel%==0 (
  start "" pyw -3 cline_auto_continue.py --autostart --project Jobscraper-next --tab dots %*
) else (
  start "" pythonw cline_auto_continue.py --autostart --project Jobscraper-next --tab dots %*
)
