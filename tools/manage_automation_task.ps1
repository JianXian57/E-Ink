param(
    [ValidateSet('Plan','Install','Status','Disable','Enable','Uninstall','Run')]
    [string]$Action = 'Status',
    [switch]$Disabled
)
$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$config = Get-Content -LiteralPath (Join-Path $ProjectRoot 'automation_config.json') -Raw -Encoding UTF8 | ConvertFrom-Json
$taskName = [string]$config.task_name
$python = Join-Path $ProjectRoot '.venv\Scripts\pythonw.exe'
$script = Join-Path $ProjectRoot 'automation.py'
$sid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
if ($identity -match 'CodexSandbox' -or $sid -eq 'S-1-5-18') { throw 'Use the signed-in Windows account, never SYSTEM/sandbox.' }
if (!(Test-Path -LiteralPath $python) -or !(Test-Path -LiteralPath $script)) { throw 'Existing venv/pythonw or automation.py is missing.' }
function EscapeXml([string]$value) { [System.Security.SecurityElement]::Escape($value) }
$xmlPython = EscapeXml $python
$xmlArgs = EscapeXml ('"' + $script + '" --once')
$xmlDirectory = EscapeXml $ProjectRoot
$xmlName = EscapeXml $taskName
$start = (Get-Date).AddMinutes([int]$config.query_interval_minutes).ToString('yyyy-MM-ddTHH:mm:sszzz')
$enabled = if ($Disabled) { 'false' } else { 'true' }
$xml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>AI eink dashboard; current-user, one check per invocation.</Description><URI>\$xmlName</URI></RegistrationInfo>
  <Triggers>
    <LogonTrigger id="CurrentUserLogon"><Enabled>true</Enabled><UserId>$sid</UserId><Delay>PT$($config.login_delay_seconds)S</Delay></LogonTrigger>
    <TimeTrigger id="PeriodicCheck"><Repetition><Interval>PT$($config.query_interval_minutes)M</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition><StartBoundary>$start</StartBoundary><Enabled>true</Enabled></TimeTrigger>
  </Triggers>
  <Principals><Principal id="CurrentUser"><UserId>$sid</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy><DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries><StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate><StartWhenAvailable>true</StartWhenAvailable><RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand><Enabled>$enabled</Enabled><Hidden>true</Hidden><RunOnlyIfIdle>false</RunOnlyIfIdle><WakeToRun>false</WakeToRun><ExecutionTimeLimit>PT30M</ExecutionTimeLimit><Priority>7</Priority>
  </Settings>
  <Actions Context="CurrentUser"><Exec><Command>$xmlPython</Command><Arguments>$xmlArgs</Arguments><WorkingDirectory>$xmlDirectory</WorkingDirectory></Exec></Actions>
</Task>
"@
$output = Join-Path $ProjectRoot 'output\automation'
if ($Action -eq 'Plan' -or $Action -eq 'Install') {
    New-Item -ItemType Directory -Path $output -Force | Out-Null
    [System.IO.File]::WriteAllText((Join-Path $output 'task.xml'), $xml, [System.Text.Encoding]::Unicode)
}
if ($Action -eq 'Plan') {
    @{TaskName=$taskName; User=$identity; LoginDelaySeconds=$config.login_delay_seconds; IntervalMinutes=$config.query_interval_minutes; Execute=$python; WorkingDirectory=$ProjectRoot; Xml=(Join-Path $output 'task.xml')} | ConvertTo-Json
    exit 0
}
$existing = Get-ScheduledTask -TaskName $taskName -TaskPath '\' -ErrorAction SilentlyContinue
if ($existing) {
    if ($existing.Actions.Count -ne 1 -or $existing.Actions[0].Execute -ne $python -or $existing.Actions[0].Arguments -ne ('"'+$script+'" --once')) {
        throw 'Task name belongs to another action; it was not modified.'
    }
    $ownerSid = $existing.Principal.UserId
    if ($ownerSid -ne $sid) {
        try { $ownerSid = (New-Object System.Security.Principal.NTAccount($ownerSid)).Translate([System.Security.Principal.SecurityIdentifier]).Value }
        catch { throw 'Task owner could not be verified; it was not modified.' }
    }
    if ($ownerSid -ne $sid) { throw 'Task belongs to a different user; it was not modified.' }
}
switch ($Action) {
    'Install' { Register-ScheduledTask -TaskName $taskName -TaskPath '\' -Xml $xml -Force | Out-Null }
    'Disable' { if (!$existing) { throw 'Task not installed.' }; Disable-ScheduledTask -TaskName $taskName -TaskPath '\' | Out-Null }
    'Enable' { if (!$existing) { throw 'Task not installed.' }; Enable-ScheduledTask -TaskName $taskName -TaskPath '\' | Out-Null }
    'Uninstall' { if ($existing) { Unregister-ScheduledTask -TaskName $taskName -TaskPath '\' -Confirm:$false }; @{Installed=$false;TaskName=$taskName}|ConvertTo-Json;exit 0 }
    'Run' { if (!$existing) { throw 'Task not installed.' }; Start-ScheduledTask -TaskName $taskName -TaskPath '\'; @{Started=$true;TaskName=$taskName}|ConvertTo-Json;exit 0 }
}
$task = Get-ScheduledTask -TaskName $taskName -TaskPath '\' -ErrorAction SilentlyContinue
if (!$task) { @{Installed=$false;TaskName=$taskName}|ConvertTo-Json;exit 0 }
$info = Get-ScheduledTaskInfo -TaskName $taskName -TaskPath '\'
$status = [ordered]@{Installed=$true;TaskName=$taskName;State=[string]$task.State;User=$task.Principal.UserId;
    LogonType=[string]$task.Principal.LogonType;RunLevel=[string]$task.Principal.RunLevel;Execute=$task.Actions[0].Execute;
    Arguments=$task.Actions[0].Arguments;WorkingDirectory=$task.Actions[0].WorkingDirectory;
    NextRunTime=([DateTimeOffset]$info.NextRunTime).ToString('o');LastRunTime=([DateTimeOffset]$info.LastRunTime).ToString('o');LastTaskResult=$info.LastTaskResult;
    MultipleInstances=[string]$task.Settings.MultipleInstances;WakeToRun=$task.Settings.WakeToRun;
    StartWhenAvailable=$task.Settings.StartWhenAvailable;RestartCount=$task.Settings.RestartCount;
    Triggers=@($task.Triggers|ForEach-Object { @{Type=$_.CimClass.CimClassName;StartBoundary=$_.StartBoundary;Delay=$_.Delay;Interval=$_.Repetition.Interval;UserId=$_.UserId} })}
[System.IO.File]::WriteAllText((Join-Path $output 'task_status.json'), ($status|ConvertTo-Json -Depth 7), (New-Object System.Text.UTF8Encoding($false)))
$status | ConvertTo-Json -Depth 7
