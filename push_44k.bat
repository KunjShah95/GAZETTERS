@echo off
REM Scrape to 44,000 gazettes (resumable), refresh the index, then push every
REM PDF plus the CSV and databases to the R2 bucket. Safe to stop and re-run:
REM the scrape resumes and the R2 sync only uploads files the bucket lacks.
REM Progress: data\push_44k.log, data\run_44k.log, data\scraper.log
cd /d "%~dp0"

echo [%date% %time%] push_44k start>> data\push_44k.log
call "%~dp0run_44k.bat"
if errorlevel 1 goto :error

echo [%date% %time%] R2 sync start>> data\push_44k.log
py r2_store.py sync-pdfs --workers 8 >> data\push_44k.log 2>&1
if errorlevel 1 goto :error
py r2_store.py upload-index >> data\push_44k.log 2>&1
if errorlevel 1 goto :error

echo [%date% %time%] push_44k done>> data\push_44k.log
exit /b 0

:error
echo [%date% %time%] push_44k FAILED - re-run push_44k.bat to resume>> data\push_44k.log
exit /b 1
