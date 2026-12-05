@echo off
REM Grow the index to ~44,000 gazettes and put it live. Safe to stop and re-run:
REM the scraper resumes from data\state.json, text extraction is cached, and the
REM live index is only replaced once the new one is fully built.
REM Expect many hours (metadata ~5 h at polite delays, then PDFs ~28 GB).
cd /d "%~dp0"

echo [%date% %time%] scrape start>> data\run_44k.log
py scrape_watchdog.py -- py gazette_scraper.py --limit 44000 --out data --workers 3 --delay 1 --timeout 90 --no-excel
if errorlevel 1 goto :error

echo [%date% %time%] refresh start>> data\run_44k.log
call "%~dp0refresh_index.bat"
if errorlevel 1 goto :error

echo [%date% %time%] done>> data\run_44k.log
exit /b 0

:error
echo [%date% %time%] FAILED (see data\scraper.log)>> data\run_44k.log
exit /b 1
