@echo off
rem Splitarr GPU worker - started at boot by the "Splitarr Worker" scheduled task.
rem C:\Splitarr\worker.env (not in git) holds SPLITARR_URL=... and SPLITARR_WORKER_TOKEN=...
for /f "usebackq eol=# tokens=1,* delims==" %%a in ("C:\Splitarr\worker.env") do set "%%a=%%b"
set SPLITARR_ROOT=C:\Splitarr
set PATH=C:\Splitarr\tools;%PATH%
cd /d C:\Splitarr\worker
C:\Splitarr\venv\Scripts\python.exe -u worker.py >> C:\Splitarr\worker.log 2>&1
