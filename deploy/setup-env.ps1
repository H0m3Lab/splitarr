# Splitarr: one-time environment setup on the GPU PC (idempotent)
$ErrorActionPreference = 'Stop'
$root = 'C:\Splitarr'
# A folder an earlier run did not lock (owner not Administrators/SYSTEM, or rules not protected) may hold planted
# programs (venv\python.exe, ffmpeg.exe) that this elevated script would run: start it over from nothing.
if (Test-Path $root) {
  $a = Get-Acl $root
  $trusted = $a.AreAccessRulesProtected -and ($a.Owner -in 'BUILTIN\Administrators', 'NT AUTHORITY\SYSTEM')
  if (-not $trusted) { Write-Host "C:\Splitarr was not set up by this installer: removing it and starting over"; Remove-Item -Recurse -Force $root }
}
New-Item -ItemType Directory -Force $root, "$root\app", "$root\models", "$root\data", "$root\tools" | Out-Null
# Lock the folder before anything runnable lands in it (see lock-folder.ps1).
& (Join-Path $PSScriptRoot 'lock-folder.ps1') -Root $root
$log = "$root\setup.log"
function Log($m) { "$(Get-Date -Format s) $m" | Tee-Object -FilePath $log -Append }
if (-not (Test-Path "$root\venv\Scripts\python.exe")) {
  Log 'creating venv'
  & 'C:\Program Files\Python312\python.exe' -m venv "$root\venv"
}
$py = "$root\venv\Scripts\python.exe"
Log 'pip upgrade'
& $py -m pip install -q --upgrade pip 2>&1 | Out-File -Append $log
Log 'torch cu128'
& $py -m pip install -q torch torchaudio --index-url https://download.pytorch.org/whl/cu128 2>&1 | Out-File -Append $log
Log 'audio-separator + web + yt-dlp'
& $py -m pip install -q "audio-separator[gpu]" "yt-dlp[default]" fastapi "uvicorn[standard]" python-multipart audioread requests 2>&1 | Out-File -Append $log
# audio-separator pulls the CPU-only torch from PyPI; put the CUDA build back
Log 'torch cu128 (again, after audio-separator)'
& $py -m pip install -q --force-reinstall --no-deps torch torchaudio --index-url https://download.pytorch.org/whl/cu128 2>&1 | Out-File -Append $log
# ffmpeg (own copy, independent of other apps)
if (-not (Test-Path "$root\tools\ffmpeg.exe")) {
  Log 'ffmpeg download'
  $z = "$env:TEMP\ffmpeg-ess.zip"
  Invoke-WebRequest -UseBasicParsing https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip -OutFile $z
  $x = "$env:TEMP\ffmpeg-ess"; Remove-Item -Recurse -Force $x -ErrorAction SilentlyContinue
  Expand-Archive $z $x
  Get-ChildItem $x -Recurse -Include ffmpeg.exe,ffprobe.exe | Copy-Item -Destination "$root\tools"
}
# deno = JS runtime yt-dlp needs for YouTube
if (-not (Test-Path "$root\tools\deno.exe")) {
  Log 'deno download'
  $z = "$env:TEMP\deno.zip"
  Invoke-WebRequest -UseBasicParsing https://github.com/denoland/deno/releases/latest/download/deno-x86_64-pc-windows-msvc.zip -OutFile $z
  Expand-Archive -Force $z "$root\tools"
}
Log ('torch check: ' + (& $py -c "import torch;print(torch.__version__, torch.cuda.is_available())"))
Log 'DONE'
