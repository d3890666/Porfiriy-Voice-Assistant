param(
    [string]$TaskName = "PorfiriyAgyBridge",
    [string]$UpdateTaskName = "PorfiriyAgyNightlyUpdate",
    [string]$PythonExe = "C:\Users\denis\AppData\Local\Programs\Python\Python311\pythonw.exe",
    [int]$Port = 8790
)

$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ServerPy = Join-Path $ScriptDir "server.py"
$AgyExe = Join-Path $env:LOCALAPPDATA "agy\bin\agy.exe"

if (-not (Test-Path $PythonExe)) {
    $PythonExe = (Get-Command pythonw -ErrorAction SilentlyContinue).Source
    if (-not $PythonExe) {
        $PythonExe = (Get-Command python -ErrorAction Stop).Source
    }
}

$StateDir = Join-Path $env:LOCALAPPDATA "PorfiriyAgyBridge"
New-Item -ItemType Directory -Force -Path $StateDir | Out-Null

$CfgPath = Join-Path $StateDir "config.json"
if (-not (Test-Path $CfgPath)) {
    $bytes = New-Object byte[] 32
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    $token = -join ($bytes | ForEach-Object { $_.ToString("x2") })
    $cfg = [ordered]@{
        host = "0.0.0.0"
        port = $Port
        auto_update_hour = 4
        token = $token
        agy_path = $AgyExe
    }
    [System.IO.File]::WriteAllText($CfgPath, ($cfg | ConvertTo-Json -Depth 4), (New-Object System.Text.UTF8Encoding($false)))
    Write-Host "Created config at $CfgPath"
}

$bridgeAction = New-ScheduledTaskAction -Execute $PythonExe -Argument "`"$ServerPy`"" -WorkingDirectory $ScriptDir
$bridgeTrigger = New-ScheduledTaskTrigger -AtStartup
$bridgeSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 5 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit (New-TimeSpan -Days 365)
$bridgePrincipal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType S4U -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName -Action $bridgeAction -Trigger $bridgeTrigger -Settings $bridgeSettings -Principal $bridgePrincipal -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName
Write-Host "Registered and started boot-time task '$TaskName' on port $Port."

if (Test-Path $AgyExe) {
    $updAction = New-ScheduledTaskAction -Execute $AgyExe -Argument "update" -WorkingDirectory $ScriptDir
    $updTrigger = New-ScheduledTaskTrigger -Daily -At 4:00AM
    $updSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
    $updPrincipal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType S4U -RunLevel Limited
    Register-ScheduledTask -TaskName $UpdateTaskName -Action $updAction -Trigger $updTrigger -Settings $updSettings -Principal $updPrincipal -Force | Out-Null
    Write-Host "Registered nightly update task '$UpdateTaskName' at 04:00 AM daily."
}
