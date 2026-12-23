# Splitarr: one-time environment setup on the GPU PC (idempotent). Run as admin from this deploy folder.
# Creates C:\Splitarr, locks it (lock-folder.ps1), and installs Python packages, ffmpeg and deno from the internet.
# Afterwards: copy the worker files, write worker.env, run install-task.ps1 (README).
$ErrorActionPreference = 'Stop'
$root = 'C:\Splitarr'
# A folder an earlier run did not lock (owner not Administrators/SYSTEM, or rules not protected) may hold planted
# programs (venv\python.exe, ffmpeg.exe) that this elevated script would run: start it over from nothing.
if (Test-Path $root) {
  $a = Get-Acl $root
  # by SID (Administrators, SYSTEM): Windows translates the names, and an unknown name would delete a good install
  $owner = $a.GetOwner([System.Security.Principal.SecurityIdentifier]).Value
  $trusted = $a.AreAccessRulesProtected -and ($owner -in 'S-1-5-32-544', 'S-1-5-18')
  if (-not $trusted) { Write-Host "C:\Splitarr was not set up by this installer: removing it and starting over"; Remove-Item -Recurse -Force $root }
}
New-Item -ItemType Directory -Force $root, "$root\app", "$root\models", "$root\data", "$root\tools" | Out-Null
# Lock the folder before anything runnable lands in it (see lock-folder.ps1).
& (Join-Path $PSScriptRoot 'lock-folder.ps1') -Root $root
# --- Python environment
$log = "$root\setup.log"
function Log($m) { "$(Get-Date -Format s) $m" | Tee-Object -FilePath $log -Append }
if (-not (Test-Path "$root\venv\Scripts\python.exe")) {
  Log 'creating venv'
  & 'C:\Program Files\Python312\python.exe' -m venv "$root\venv"
}
$py = "$root\venv\Scripts\python.exe"
# Every package gets the exact version from worker-constraints.txt, so a new install equals the tested one.
$pins = Join-Path $PSScriptRoot 'worker-constraints.txt'
if (-not (Test-Path $pins)) { throw "worker-constraints.txt is missing next to setup-env.ps1" }
function Invoke-Pip {
  $ErrorActionPreference = 'Continue'   # pip writes warnings to stderr; only its exit code counts
  & $py -m pip -q @args 2>&1 | Out-File -Append $log
  if ($LASTEXITCODE) { throw "pip failed (exit code $LASTEXITCODE), see $log" }
}
# A download is used only when its SHA-256 is the expected one. It lands in data\, which only Administrators can
# change, so nothing can swap it between the check and the unpacking.
function Get-Checked($Url, $Sha256, $Name) {
  $file = "$root\data\$Name"
  Invoke-WebRequest -UseBasicParsing $Url -OutFile $file
  $got = (Get-FileHash $file -Algorithm SHA256).Hash
  if ($got -ne $Sha256) { Remove-Item $file; throw "$Name has the wrong checksum ($got), nothing was installed from it" }
  $file
}
# --- Packages
Log 'pip upgrade'
Invoke-Pip install -c $pins --upgrade pip
Log 'torch cu128'
# --no-deps: PyTorch's own index lacks some pinned versions of what torch needs; the next step gets those from PyPI
Invoke-Pip install -c $pins --no-deps torch torchaudio --index-url https://download.pytorch.org/whl/cu128
Log 'audio-separator + web + yt-dlp'
Invoke-Pip install -c $pins "audio-separator[gpu]" "yt-dlp[default]" fastapi "uvicorn[standard]" python-multipart audioread requests
# audio-separator pulls the CPU-only torch from PyPI; put the CUDA build back
Log 'torch cu128 (again, after audio-separator)'
Invoke-Pip install -c $pins --force-reinstall --no-deps torch torchaudio --index-url https://download.pytorch.org/whl/cu128
# --- Programs
# ffmpeg (own copy, independent of other apps)
if (-not (Test-Path "$root\tools\ffmpeg.exe")) {
  Log 'ffmpeg download'
  $z = Get-Checked 'https://github.com/GyanD/codexffmpeg/releases/download/9.1/ffmpeg-9.1-essentials_build.zip' `
    'b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd' 'ffmpeg.zip'
  $x = "$root\data\ffmpeg"; Remove-Item -Recurse -Force $x -ErrorAction SilentlyContinue
  Expand-Archive $z $x
  Get-ChildItem $x -Recurse -Include ffmpeg.exe,ffprobe.exe | Copy-Item -Destination "$root\tools"
  Remove-Item -Recurse -Force $x, $z
}
# deno = JS runtime yt-dlp needs for YouTube
if (-not (Test-Path "$root\tools\deno.exe")) {
  Log 'deno download'
  $z = Get-Checked 'https://github.com/denoland/deno/releases/download/v2.9.8/deno-x86_64-pc-windows-msvc.zip' `
    'cba84b26e0df5ae7f74fc66b86a95b866872a86292ebd84fa1e959927edd93bf' 'deno.zip'
  Expand-Archive -Force $z "$root\tools"
  Remove-Item $z
}
# --- Check: PyTorch loads and sees the graphics card. A failure here means the worker would not work.
$ErrorActionPreference = 'Continue'   # python's warnings go to stderr
$torch = (& $py -c "import torch;print(torch.__version__, torch.cuda.is_available())" 2>$null) | Select-Object -Last 1
if ($LASTEXITCODE) {
  Log 'torch check: PyTorch does not load'
  Write-Error ('PyTorch does not load. Usually Microsoft Visual C++ Redistributable (x64) is missing: install it from ' +
    'https://aka.ms/vs/17/release/vc_redist.x64.exe and run this script again.')
  exit 1
}
Log "torch check: $torch"
Log 'DONE'
