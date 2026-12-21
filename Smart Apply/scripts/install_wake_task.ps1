# Night wake (Alex, 2026-12-15: "Yes, hourly"). The PC sleeps from about 1-2 AM to 9-10 AM, so postings found
# overnight waited 7 to 9 hours. This task wakes it every hour from 0:00 to 10:00 ("wake to run"; wake timers are
# allowed on AC) and runs `smartapply wake`, which holds the system (not the display) awake 20 minutes, longer while
# a fill runs, so both serve processes poll every board and apply. Then Windows sleeps again by itself.
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$py = "C:\Users\Alex\AppData\Local\Programs\Python\Python312\pythonw.exe"
if (-not (Test-Path $py)) { $py = (Get-Command pythonw).Source }
$taskName = "AutoJobApplierWake"
$action = New-ScheduledTaskAction -Execute $py -Argument "-m smartapply wake --minutes 20" -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Daily -At "00:00"
$rep = New-ScheduledTaskTrigger -Once -At "00:00" -RepetitionInterval (New-TimeSpan -Hours 1) -RepetitionDuration (New-TimeSpan -Hours 10)
$trigger.Repetition = $rep.Repetition
$settings = New-ScheduledTaskSettingsSet -WakeToRun -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Hours 1) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -RunLevel Limited -Force | Out-Null
$t = Get-ScheduledTask -TaskName $taskName
Write-Host "Task '$taskName': $($t.State), wake to run: $($t.Settings.WakeToRun)"
Write-Host "Next runs:" ((Get-ScheduledTaskInfo -TaskName $taskName).NextRunTime)
