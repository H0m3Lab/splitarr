# Splitarr worker: register the boot task (idempotent). Run as admin on the GPU PC.
#   .\install-task.ps1                 # task runs as the current user
#   .\install-task.ps1 -User someone   # or as another local account
# The worker only makes outgoing connections, so no firewall rule is needed.
param([string]$User = $env:USERNAME)
$ErrorActionPreference = 'Stop'
$account = "$env:COMPUTERNAME\$User"
if (-not (Test-Path 'C:\Splitarr\worker.env')) { throw 'Create C:\Splitarr\worker.env first (SPLITARR_URL + SPLITARR_WORKER_TOKEN).' }
# the token file: only this account, SYSTEM and Administrators (by SID: Windows translates the names) may read it
icacls 'C:\Splitarr\worker.env' /inheritance:r /grant:r "${account}:F" '*S-1-5-18:F' '*S-1-5-32-544:F' | Out-Null
# the worker account may write only where the worker writes (work\, models\, worker.log)
& (Join-Path $PSScriptRoot 'lock-folder.ps1') -Root 'C:\Splitarr' -Account $account
# --- The boot task: no time limit, up to 3 restarts a minute apart, and no admin rights for the worker.
# S4U = it runs without anyone signed in and without a stored password.
$act  = New-ScheduledTaskAction -Execute 'C:\Splitarr\serve-worker.cmd'
$trig = New-ScheduledTaskTrigger -AtStartup
$prin = New-ScheduledTaskPrincipal -UserId $account -LogonType S4U -RunLevel Limited
$set  = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName 'Splitarr Worker' -Action $act -Trigger $trig -Principal $prin -Settings $set -Force | Out-Null
Start-ScheduledTask -TaskName 'Splitarr Worker'
"installed (runs as $account)"
