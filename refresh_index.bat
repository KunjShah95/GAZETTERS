@echo off
REM Rebuild the search index from data\ and swap it in WITHOUT stopping the portal.
REM Builds into portal\gazettes_new.db, extracts text for any new PDFs (resumable,
REM cached in portal\text.db), rebuilds with that text, then swaps it live.
cd /d "%~dp0"

py portal\build_db.py --db portal\gazettes_new.db
if errorlevel 1 goto :error

py portal\extract_text.py --src-db portal\gazettes_new.db --workers 3
if errorlevel 1 goto :error

py portal\build_db.py --db portal\gazettes_new.db
if errorlevel 1 goto :error

py portal\swap_db.py portal\gazettes_new.db portal\gazettes.db
if errorlevel 1 goto :error

echo.
echo Index refreshed.
exit /b 0

:error
echo.
echo Refresh failed. Check the message above; the live index was not changed.
exit /b 1
