@echo off
REM Monthly gazette update: scrape the last 45 days, merge, download PDFs,
REM refresh the live index, then upload PDFs + index to the R2 bucket.
REM Run by the GazetteMonthlyUpdate scheduled task (register_monthly_task.bat).
cd /d "%~dp0"
py monthly_update.py %*
exit /b %errorlevel%
