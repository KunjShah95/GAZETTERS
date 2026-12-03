@echo off
REM Convenience launcher for the latest ~2000 gazette records.
py "%~dp0gazette_scraper.py" --limit 2000 %*
