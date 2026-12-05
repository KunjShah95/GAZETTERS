@echo off
REM Registers a Windows scheduled task that runs monthly_update.bat at 02:00 on
REM the 1st of every month (as the current user, only while logged on).
REM Remove it with:  schtasks /Delete /TN GazetteMonthlyUpdate /F
cd /d "%~dp0"
schtasks /Create /F /TN "GazetteMonthlyUpdate" /SC MONTHLY /D 1 /ST 02:00 ^
  /TR "\"%~dp0monthly_update.bat\""
if errorlevel 1 exit /b 1
schtasks /Query /TN "GazetteMonthlyUpdate" /V /FO LIST | findstr /I "TaskName Next Status"
