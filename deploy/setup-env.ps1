# Splitarr: one-time environment setup on the GPU PC (idempotent). Run as admin from this deploy folder.
# Creates C:\Splitarr, locks it (lock-folder.ps1), and installs Python packages, ffmpeg and deno from the internet.
# Afterwards: copy the worker files, write worker.env, run install-task.ps1 (README).
#Requires -Version 5.1
$ErrorActionPreference = 'Stop'
if ($PSVersionTable.PSEdition -ne 'Desktop') { throw 'Run this with Windows PowerShell 5.1 (powershell.exe), not pwsh.' }
$root = 'C:\Splitarr'
# Trust C:\Splitarr only if it looks exactly like lock-folder.ps1 left it: owner Administrators or SYSTEM, protected
# rules, and nobody but Administrators/SYSTEM may change it (Users: read and run only). Checked by SID, so it works on
# every Windows language. Anything else may hold planted programs (venv\python.exe) that this elevated script would
# run: it is moved aside (never deleted recursively: a planted link would make that delete other folders).
function Test-Trusted([string]$path) {
  $a = Get-Acl $path
  $owner = $a.GetOwner([System.Security.Principal.SecurityIdentifier]).Value
  if (-not $a.AreAccessRulesProtected -or $owner -notin 'S-1-5-32-544', 'S-1-5-18') { return $false }
  foreach ($r in $a.GetAccessRules($true, $true, [System.Security.Principal.SecurityIdentifier])) {
    $sid = $r.IdentityReference.Value
    if ($sid -in 'S-1-5-32-544', 'S-1-5-18') { continue }
    $readRun = [System.Security.AccessControl.FileSystemRights]'ReadAndExecute, Synchronize'
    if ($sid -eq 'S-1-5-32-545' -and $r.AccessControlType -eq 'Allow' -and (($r.FileSystemRights -band (-bnot $readRun)) -eq 0)) { continue }
    if ($r.AccessControlType -eq 'Deny') { continue }
    return $false
  }
  return $true
}
# Creates the folder with the rules Test-Trusted expects.
function New-LockedFolder([string]$path) {
  $acl = New-Object System.Security.AccessControl.DirectorySecurity
  $acl.SetAccessRuleProtection($true, $false)
  $acl.SetOwner((New-Object System.Security.Principal.SecurityIdentifier 'S-1-5-32-544'))
  foreach ($r in @(@('S-1-5-32-544', 'FullControl'), @('S-1-5-18', 'FullControl'), @('S-1-5-32-545', 'ReadAndExecute'))) {
    $sid = New-Object System.Security.Principal.SecurityIdentifier $r[0]
    $acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule $sid, $r[1],
      'ContainerInherit,ObjectInherit', 'None', 'Allow'))
  }
  [void][System.IO.Directory]::CreateDirectory($path, $acl)   # created locked: no moment where others may write
}
# --- The folder: keep a trusted one, move any other aside, then check again
if ((Test-Path $root) -and -not (Test-Trusted $root)) {
  $aside = "$root.untrusted-$(Get-Date -Format yyyyMMdd-HHmmss)"
  Write-Host "$root was not set up by this installer: moved to $aside (check it, then delete it) and starting over"
  Rename-Item -LiteralPath $root -NewName (Split-Path -Leaf $aside)
}
if (-not (Test-Path $root)) { New-LockedFolder $root }
if (-not (Test-Trusted $root)) { throw "$root changed while it was being created; run setup-env.ps1 again" }
# the worker account of an existing install keeps its write access to work\, models\, worker.log on updates
$account = ''
$task = Get-ScheduledTask -TaskName 'Splitarr Worker' -ErrorAction SilentlyContinue
if ($task) { $account = $task.Principal.UserId; if ($account -notmatch '\\') { $account = "$env:COMPUTERNAME\$account" } }
& (Join-Path $PSScriptRoot 'lock-folder.ps1') -Root $root -Account $account
New-Item -ItemType Directory -Force "$root\worker", "$root\models", "$root\work", "$root\data", "$root\tools" | Out-Null
$log = "$root\setup.log"
function Log($m) { "$(Get-Date -Format s) $m" | Tee-Object -FilePath $log -Append }
# This script runs elevated, but the environment comes from the (unelevated) user who may be the worker account:
# PYTHONPATH, PIP_CONFIG_FILE... set there would run code or pick packages as Administrator. Clear them, and run
# Python isolated (-I: no environment, no user site-packages) and pip --isolated (no config files).
Get-ChildItem Env: | Where-Object { $_.Name -like 'PYTHON*' -or $_.Name -like 'PIP_*' } | ForEach-Object { Remove-Item "Env:$($_.Name)" }
# The same for a proxy or certificate setting (it could swap the downloads), pip's cache and the temp folder: both are
# in the user's own profile. Downloads are never taken from the cache, and temporary files go in the locked folder.
foreach ($n in 'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY', 'REQUESTS_CA_BUNDLE', 'CURL_CA_BUNDLE', 'SSL_CERT_FILE', 'SSL_CERT_DIR') {
  Remove-Item "Env:$n" -ErrorAction SilentlyContinue
}
# --- Python environment
$tmp = "$root\setup-tmp"
if (Test-Path $tmp) { Remove-Item -Recurse -Force -LiteralPath $tmp }
New-Item -ItemType Directory $tmp | Out-Null
$env:TEMP = $tmp; $env:TMP = $tmp
if (-not (Test-Path "$root\venv\Scripts\python.exe")) {
  Log 'creating venv'
  & 'C:\Program Files\Python312\python.exe' -I -m venv "$root\venv"
}
$py = "$root\venv\Scripts\python.exe"
# Every package gets the exact version from worker-constraints.txt, so a new install equals the tested one.
$pins = Join-Path $PSScriptRoot 'worker-constraints.txt'
if (-not (Test-Path $pins)) { throw "worker-constraints.txt is missing next to setup-env.ps1" }
function Invoke-Pip {
  $ErrorActionPreference = 'Continue'   # pip writes warnings to stderr; only its exit code counts
  & $py -I -m pip --isolated --no-cache-dir -q @args 2>&1 | Out-File -Append $log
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
Remove-Item -Recurse -Force -LiteralPath $tmp -ErrorAction SilentlyContinue
# --- Check: PyTorch loads and sees the graphics card. A failure here means the worker would not work.
$ErrorActionPreference = 'Continue'   # python's warnings go to stderr
$torch = (& $py -I -c "import torch;print(torch.__version__, torch.cuda.is_available())" 2>$null) | Select-Object -Last 1
if ($LASTEXITCODE) {
  Log 'torch check: PyTorch does not load'
  Write-Error ('PyTorch does not load. Usually Microsoft Visual C++ Redistributable (x64) is missing: install it from ' +
    'https://aka.ms/vs/17/release/vc_redist.x64.exe and run this script again.')
  exit 1
}
Log "torch check: $torch"
Log 'DONE'
