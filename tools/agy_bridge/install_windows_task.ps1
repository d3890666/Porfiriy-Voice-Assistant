param(
    [string]$TaskName = "PorfiriyAgyBridge",
    [string]$PythonExe = "C:\Users\denis\AppData\Local\Programs\Python\Python311\pythonw.exe",
    [int]$Port = 8790
)

$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ServerPy = Join-Path $ScriptDir "server.py"
if (-not (Test-Path $PythonExe)) {
    $PythonExe = (Get-Command pythonw -ErrorAction SilentlyContinue).Source
    if (-not $PythonExe) {
        $PythonExe = (Get-Command python -ErrorAction Stop).Source
    }
}

$StateDir = Join-Path $env:LOCALAPPDATA "PorfiriyAgyBridge"
New-Item -ItemType Directory -Force -Path $StateDir | Out-Null

# Ensure config exists with generated Bearer token
$CfgPath = Join-Path $StateDir "config.json"
if (-not (Test-Path $CfgPath)) {
    $bytes = New-Object byte[] 32
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    $token = -join ($bytes | ForEach-Object { $_.ToString("x2") })
    $agyPath = Join-Path $env:LOCALAPPDATA "agy\bin\agy.exe"
    $cfg = [ordered]@{
        host = "0.0.0.0"
        port = $Port
        token = $token
        agy_path = $agyPath
    }
    $jsonText = $cfg | ConvertTo-Json -Depth 4
    [System.IO.File]::WriteAllText($CfgPath, $jsonText, (New-Object System.Text.UTF8Encoding($false)))
    Write-Host "Created config at $CfgPath"
}

try {
    $Action = New-ScheduledTaskAction -Execute $PythonExe -Argument "`"$ServerPy`"" -WorkingDirectory $ScriptDir
    $Trigger = New-ScheduledTaskTrigger -AtLogOn
    $Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit (New-TimeSpan -Days 365)
    Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Force | Out-Null
    Start-ScheduledTask -TaskName $TaskName
    Write-Host "Registered and started scheduled task '$TaskName' on port $Port."
} catch {
    Write-Warning "ScheduledTask registration denied (non-admin): $($_.Exception.Message)"
    Write-Host "Installing user Startup launcher instead..."
    $StartupDir = [Environment]::GetFolderPath("Startup")
    $VbsPath = Join-Path $StartupDir "$TaskName.vbs"
    $vbs = "Set sh = CreateObject(`"WScript.Shell`")`r`nsh.CurrentDirectory = `"$ScriptDir`"`r`nsh.Run `"`"`"$PythonExe`"`" `"`"$ServerPy`"`"`", 0, False`r`n"
    [System.IO.File]::WriteAllText($VbsPath, $vbs, (New-Object System.Text.UTF8Encoding($false)))
    Start-Process -FilePath $PythonExe -ArgumentList "`"$ServerPy`"" -WorkingDirectory $ScriptDir -WindowStyle Hidden
    Write-Host "Created Startup launcher at $VbsPath and started bridge in background."
}
Write-Host "State/config path: $CfgPath"
