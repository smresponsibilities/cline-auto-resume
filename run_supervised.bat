@echo off
cd /d "%~dp0"
py -3 -c "import uiautomation" 2>nul
if errorlevel 1 (
    echo Run run.bat once to install the required dependency.
    exit /b 1
)
py -3 supervisor.py
