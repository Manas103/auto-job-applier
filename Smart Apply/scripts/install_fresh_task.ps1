# Registers SmartApplyFreshFill: fresh-first fills at 9 AM, 1 PM and 6 PM daily (Alex, 2026-11-15: apply within
# 4 days of posting). Fills up to 15 jobs posted in the last batch.fresh_days (4) days, best company first, and labels
# each tab [SUBMIT] or [YOU]. --skip-if-busy makes a run a no-op while another fill or batch is running.
# Interactive user and pythonw (no console window), like the SmartApply task, because the SmartApply Chrome window
# only exists for the logged-on user.
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$py = "C:\Users\Alex\AppData\Local\Programs\Python\Python312\pythonw.exe"
if (-not (Test-Path $py)) { $py = (Get-Command pythonw).Source }
$taskName = "SmartApplyFreshFill"

$action = New-ScheduledTaskAction -Execute $py -Argument "-m smartapply --quiet batch --fresh --n 15 --skip-if-busy" -WorkingDirectory $root
$triggers = @("09:00", "13:00", "18:00") | ForEach-Object { New-ScheduledTaskTrigger -Daily -At $_ }
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Hours 4) -MultipleInstances IgnoreNew -StartWhenAvailable -Priority 7
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $triggers -Settings $settings -RunLevel Limited -Force | Out-Null
$t = Get-ScheduledTask -TaskName $taskName
Write-Host "Task '$taskName' state: $($t.State); next run $((Get-ScheduledTaskInfo -TaskName $taskName).NextRunTime)"
