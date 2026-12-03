@echo off
REM One-time (or refresh) setup for the search portal.
REM Stop the running portal first, because build_db.py recreates the database.
cd /d "%~dp0"

py -m pip install -r requirements.txt
if errorlevel 1 goto :error

py portal\build_db.py
if errorlevel 1 goto :error

py portal\extract_text.py
if errorlevel 1 goto :error

py portal\build_db.py
if errorlevel 1 goto :error

echo.
echo Portal data is ready. Start it with run_portal.bat
exit /b 0

:error
echo.
echo Setup failed. Check the message above.
exit /b 1
