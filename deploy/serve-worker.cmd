@echo off
rem Splitarr GPU worker - started at boot by the "Splitarr Worker" scheduled task.
rem C:\Splitarr\worker.env (not in git) holds SPLITARR_URL=... and SPLITARR_WORKER_TOKEN=...
rem Only lines that start with SPLITARR_<A-Z, 0-9, _>= are used (findstr picks them; nothing is echoed or re-parsed):
rem a line like PYTHONPATH=... never reaches Python. Save worker.env without a BOM (Notepad's default).
for /f "usebackq tokens=1,* delims==" %%a in (`findstr /r /b /c:"SPLITARR_[A-Z0-9_]*=" "C:\Splitarr\worker.env"`) do set "%%a=%%b"
if not defined SPLITARR_URL (
  echo %DATE% %TIME% no SPLITARR_URL found in worker.env: save it as plain text without a BOM >> C:\Splitarr\worker.log
  exit /b 1
)
set SPLITARR_ROOT=C:\Splitarr
rem tools\ first: the worker's own ffmpeg, not another copy on this PC.
set PATH=C:\Splitarr\tools;%PATH%
cd /d C:\Splitarr\worker
rem -E: ignore PYTHON* variables, -s: no per-user site-packages, -u: the log is written line by line,
rem -X utf8: song titles in any language can be logged
C:\Splitarr\venv\Scripts\python.exe -E -s -X utf8 -u worker.py >> C:\Splitarr\worker.log 2>&1
