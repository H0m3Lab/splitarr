@echo off
rem Splitarr GPU worker - started at boot by the "Splitarr Worker" scheduled task.
rem C:\Splitarr\worker.env (not in git) holds SPLITARR_URL=... and SPLITARR_WORKER_TOKEN=...
rem Every NAME=value line of that file becomes a setting; lines that start with # are skipped.
for /f "usebackq eol=# tokens=1,* delims==" %%a in ("C:\Splitarr\worker.env") do set "%%a=%%b"
set SPLITARR_ROOT=C:\Splitarr
rem tools\ first: the worker's own ffmpeg, not another copy on this PC.
set PATH=C:\Splitarr\tools;%PATH%
cd /d C:\Splitarr\worker
rem -u writes the log line by line, so it is up to date while a song is being split.
C:\Splitarr\venv\Scripts\python.exe -u worker.py >> C:\Splitarr\worker.log 2>&1
