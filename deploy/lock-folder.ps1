# Splitarr: lock the worker folder down. Run as admin; called by setup-env.ps1 and install-task.ps1 (idempotent).
#   .\lock-folder.ps1                      # Administrators + SYSTEM may change it, everyone may read and run
#   .\lock-folder.ps1 -Account PC\user     # + the worker account may write work\, models\, worker.log only
# Why: C:\ lets every signed-in account (and service accounts such as other apps' workers) change new folders, and
# python.exe / ffmpeg.exe / serve-worker.cmd here run as the worker account and during the elevated setup.
param([string]$Root = 'C:\Splitarr', [string]$Account = '')
$ErrorActionPreference = 'Stop'
New-Item -ItemType Directory -Force $Root | Out-Null

# 0. Administrators own everything. Set-Acl below only replaces the rule list: an account that created the folder first
#    stayed its owner and could give itself write access back (owners may always change the rules).
takeown /A /R /D Y /F $Root | Out-Null

# 1. A new rule list replaces the whole old one (icacls /grant:r keeps entries for accounts it doesn't name).
$acl = New-Object System.Security.AccessControl.DirectorySecurity
$acl.SetAccessRuleProtection($true, $false)
$acl.SetOwner((New-Object System.Security.Principal.SecurityIdentifier 'S-1-5-32-544'))
foreach ($r in @(@('S-1-5-32-544', 'FullControl'), @('S-1-5-18', 'FullControl'), @('S-1-5-32-545', 'ReadAndExecute'))) {
  $sid = New-Object System.Security.Principal.SecurityIdentifier $r[0]   # Administrators, SYSTEM, Users
  $acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule $sid, $r[1],
    'ContainerInherit,ObjectInherit', 'None', 'Allow'))
}
Set-Acl -Path $Root -AclObject $acl

# 2. Everything inside gets only the inherited rules (drops planted or leftover entries). worker.env keeps its own
#    (the token file: worker account, SYSTEM, Administrators only; set by install-task.ps1).
foreach ($f in Get-ChildItem $Root -Recurse -Force) {
  if ($f.FullName -eq (Join-Path $Root 'worker.env')) { continue }
  $a = Get-Acl $f.FullName
  if ($a.AreAccessRulesProtected -or $a.Access.Where({ -not $_.IsInherited }).Count) { icacls $f.FullName /reset /Q | Out-Null }
}

# 3. The worker account may write only where the worker writes: never to venv\, tools\ or worker\, which it runs.
if ($Account) {
  New-Item -ItemType Directory -Force "$Root\work", "$Root\models" | Out-Null
  if (-not (Test-Path "$Root\worker.log")) { New-Item -ItemType File "$Root\worker.log" | Out-Null }
  icacls "$Root\work" /grant "${Account}:(OI)(CI)M" | Out-Null
  icacls "$Root\models" /grant "${Account}:(OI)(CI)M" | Out-Null
  icacls "$Root\worker.log" /grant "${Account}:M" | Out-Null
}
