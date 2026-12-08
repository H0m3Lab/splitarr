# Splitarr: stop the worker and start it again.
# Only touches Splitarr's own processes: the venv python (C:\Splitarr\venv) and its direct children.
# Never match on "worker.py" alone - other apps on the same PC may run worker scripts too.
Stop-ScheduledTask -TaskName 'Splitarr Worker' -ErrorAction SilentlyContinue
$all  = Get-CimInstance Win32_Process
$mine = @($all | Where-Object { $_.ExecutablePath -like 'C:\Splitarr\venv\*' })
$kids = @($all | Where-Object { $mine.ProcessId -contains $_.ParentProcessId })
foreach ($p in $mine + $kids) { "stopping $($p.ProcessId) $($p.Name)"; Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep 2
Start-ScheduledTask -TaskName 'Splitarr Worker'
Start-Sleep 6
$all  = Get-CimInstance Win32_Process
$mine = @($all | Where-Object { $_.ExecutablePath -like 'C:\Splitarr\venv\*' })
$mine | ForEach-Object { "running $($_.ProcessId) since $($_.CreationDate)" }
