@echo off
rem Freelance Radar - local companion (bot commands + state sync).
rem Job notifications arrive 24/7 from GitHub Actions even when PC is off.
cd /d "%~dp0"
set GIT_SYNC=1
"%LOCALAPPDATA%\Programs\Git\cmd\git.exe" pull --rebase -q
"%LOCALAPPDATA%\Programs\Python\Python312\python.exe" job_monitor.py --no-check
