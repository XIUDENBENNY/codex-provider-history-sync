param(
    [ValidateSet(
        'Status', 'Audit', 'Plan', 'Repair', 'ProviderPlan', 'ProviderSync',
        'ProjectPlan', 'ProjectRestore', 'HistoryPlan', 'HistoryRecover',
        'FullPlan', 'FullRepair', 'Backup', 'SelfTest',
        'SwitchSyncStatus', 'SwitchSyncEnable', 'SwitchSyncDisable',
        'Start', 'Stop', 'Once', 'Enable', 'Disable', 'Uninstall'
    )]
    [string]$Action = 'Status',
    [switch]$EnableUpdateRecovery,
    [switch]$RemoveGeneratedData
)

$ErrorActionPreference = 'Stop'
$CodexRoot = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $env:USERPROFILE '.codex' }
$ScriptPath = Join-Path $CodexRoot 'tools\provider_catalog_sync.py'
$HistoryRecoveryPath = Join-Path $CodexRoot 'tools\codex_history_recovery.py'
$ProviderSwitchBridgePath = Join-Path $CodexRoot 'tools\codex_provider_switch_bridge.py'
$ProviderSwitchTaskName = if ($env:CODEX_PROVIDER_SYNC_TASK_NAME) {
    $env:CODEX_PROVIDER_SYNC_TASK_NAME
} else {
    'Codex Provider Switch Sync'
}
$PreferredPython = Join-Path $env:USERPROFILE 'AppData\Local\Programs\Python\Python313\python.exe'
$PythonMarkerPath = Join-Path $CodexRoot 'tools\provider_catalog_sync_pythonw.txt'
$StartupPath = if ($env:CODEX_PROVIDER_SYNC_STARTUP_PATH) {
    $env:CODEX_PROVIDER_SYNC_STARTUP_PATH
} else {
    [Environment]::GetFolderPath('Startup')
}
$ShortcutPath = Join-Path $StartupPath 'Codex Provider Catalog Sync.lnk'
$BackupPath = Join-Path $CodexRoot 'backups_state\history-recovery'
$LegacyBackupPath = Join-Path $CodexRoot 'backups_state\provider-catalog-sync'
$AutoSyncLogPath = Join-Path $CodexRoot 'log\provider_sync_safe.log'

function Get-PythonPath {
    if ($env:CODEX_PROVIDER_SYNC_PYTHON -and (Test-Path -LiteralPath $env:CODEX_PROVIDER_SYNC_PYTHON)) {
        return $env:CODEX_PROVIDER_SYNC_PYTHON
    }
    if (Test-Path -LiteralPath $PythonMarkerPath) {
        $RecordedPythonw = (Get-Content -LiteralPath $PythonMarkerPath -Raw -Encoding UTF8).Trim()
        $RecordedPython = Join-Path (Split-Path -Parent $RecordedPythonw) 'python.exe'
        if (Test-Path -LiteralPath $RecordedPython) {
            return $RecordedPython
        }
    }
    if (Test-Path -LiteralPath $PreferredPython) {
        return $PreferredPython
    }
    $Command = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($null -eq $Command) {
        throw 'Python 3 was not found.'
    }
    return $Command.Source
}

function Get-PythonwPath {
    $PythonPath = Get-PythonPath
    $Candidate = Join-Path (Split-Path -Parent $PythonPath) 'pythonw.exe'
    if (Test-Path -LiteralPath $Candidate) {
        return $Candidate
    }
    return $PythonPath
}

function Get-LegacyProcesses {
    @(Get-CimInstance Win32_Process | Where-Object {
        $_.Name -in @('python.exe', 'pythonw.exe') -and
        $_.CommandLine -and
        $_.CommandLine.IndexOf($ScriptPath, [StringComparison]::OrdinalIgnoreCase) -ge 0
    })
}

function Stop-LegacyProcesses {
    $Processes = @(Get-LegacyProcesses)
    foreach ($Process in $Processes) {
        Stop-Process -Id $Process.ProcessId -Force
    }
    return $Processes.Count
}

function Get-ProviderSwitchBridgeProcesses {
    @(Get-CimInstance Win32_Process | Where-Object {
        $_.Name -in @('python.exe', 'pythonw.exe') -and
        $_.CommandLine -and
        $_.CommandLine.IndexOf($ProviderSwitchBridgePath, [StringComparison]::OrdinalIgnoreCase) -ge 0
    })
}

function Stop-ProviderSwitchBridgeProcesses {
    $Processes = @(Get-ProviderSwitchBridgeProcesses)
    foreach ($Process in $Processes) {
        Stop-Process -Id $Process.ProcessId -Force -ErrorAction SilentlyContinue
    }
    return $Processes.Count
}

function Enable-ProviderSwitchBridge {
    if (-not (Test-Path -LiteralPath $ProviderSwitchBridgePath)) {
        throw "Provider switch bridge not found: $ProviderSwitchBridgePath"
    }
    $PythonwPath = Get-PythonwPath
    Stop-ProviderSwitchBridgeProcesses | Out-Null
    $BridgeArguments = '"{0}" --watch --provider-mode assist --poll-seconds 0.25 --stable-seconds 0.5' -f $ProviderSwitchBridgePath
    if ($EnableUpdateRecovery) {
        $BridgeArguments += ' --update-recovery'
    }
    $Action = New-ScheduledTaskAction -Execute $PythonwPath `
        -Argument $BridgeArguments
    $Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
    $Settings = New-ScheduledTaskSettingsSet -Hidden -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
    $Principal = New-ScheduledTaskPrincipal `
        -UserId ("{0}\{1}" -f $env:USERDOMAIN, $env:USERNAME) `
        -LogonType Interactive -RunLevel Highest
    Register-ScheduledTask -TaskName $ProviderSwitchTaskName -Action $Action `
        -Trigger $Trigger -Settings $Settings -Principal $Principal `
        -Description 'Fast provider metadata assist for Codex++; optional post-update recovery' `
        -Force -ErrorAction Stop | Out-Null
    $RegisteredTask = Get-ScheduledTask -TaskName $ProviderSwitchTaskName -ErrorAction Stop
    if ($RegisteredTask.Principal.RunLevel -ne 'Highest') {
        throw "Provider switch task registration verification failed: RunLevel=$($RegisteredTask.Principal.RunLevel)"
    }
    Start-ScheduledTask -TaskName $ProviderSwitchTaskName -ErrorAction Stop
    Start-Sleep -Milliseconds 800
    $Processes = @(Get-ProviderSwitchBridgeProcesses)
    Write-Output "Fast provider assist enabled. Update recovery: $($EnableUpdateRecovery.IsPresent). Hidden watcher PIDs: $($Processes.ProcessId -join ',')"
}

function Disable-ProviderSwitchBridge {
    Stop-ScheduledTask -TaskName $ProviderSwitchTaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $ProviderSwitchTaskName -Confirm:$false -ErrorAction SilentlyContinue
    $Stopped = Stop-ProviderSwitchBridgeProcesses
    Write-Output "Provider switch sync disabled. Stopped watcher processes: $Stopped"
}

function Show-ProviderSwitchBridgeStatus {
    $Task = Get-ScheduledTask -TaskName $ProviderSwitchTaskName -ErrorAction SilentlyContinue
    $TaskInfo = if ($null -ne $Task) {
        Get-ScheduledTaskInfo -TaskName $ProviderSwitchTaskName -ErrorAction SilentlyContinue
    } else {
        $null
    }
    $Processes = @(Get-ProviderSwitchBridgeProcesses)
    [pscustomobject]@{
        Installed = Test-Path -LiteralPath $ProviderSwitchBridgePath
        TaskRegistered = $null -ne $Task
        TaskState = if ($null -ne $Task) { $Task.State } else { 'Missing' }
        LastTaskResult = if ($null -ne $TaskInfo) { $TaskInfo.LastTaskResult } else { $null }
        WatcherRunning = $Processes.Count -gt 0
        ProcessIds = ($Processes.ProcessId -join ',')
        RunLevel = if ($null -ne $Task) { $Task.Principal.RunLevel } else { 'Missing' }
        UpdateRecoveryEnabled = if ($null -ne $Task) { $Task.Actions.Arguments -match '--update-recovery' } else { $false }
        Log = Join-Path $CodexRoot 'log\provider_switch_bridge.log'
    }
    & (Get-PythonPath) $ProviderSwitchBridgePath --once
}

function Start-SafeWatcher {
    $Processes = @(Get-LegacyProcesses)
    if ($Processes.Count -gt 0) {
        Write-Output "Safe auto-sync is already running. Process IDs: $($Processes.ProcessId -join ',')"
        return
    }
    $PythonwPath = Get-PythonwPath
    $Arguments = '"{0}" --auto-sync' -f $ScriptPath
    Start-Process -FilePath $PythonwPath -ArgumentList $Arguments `
        -WorkingDirectory (Split-Path -Parent $ScriptPath) -WindowStyle Hidden
    Write-Output 'Safe auto-sync started. It will only write after all related apps have stayed closed.'
}

function Enable-SafeStartup {
    $PythonwPath = Get-PythonwPath
    $Shell = New-Object -ComObject WScript.Shell
    $Shortcut = $Shell.CreateShortcut($ShortcutPath)
    $Shortcut.TargetPath = $PythonwPath
    $Shortcut.Arguments = '"{0}" --auto-sync' -f $ScriptPath
    $Shortcut.WorkingDirectory = Split-Path -Parent $ScriptPath
    $Shortcut.Description = 'Safe deferred Codex++ provider and project synchronization'
    $Shortcut.Save()
    Start-SafeWatcher
    Write-Output "Safe auto-sync enabled at startup: $ShortcutPath"
}

function Invoke-RecoveryTool([string[]]$Arguments) {
    if (-not (Test-Path -LiteralPath $ScriptPath)) {
        throw "Recovery script not found: $ScriptPath"
    }
    $PythonPath = Get-PythonPath
    & $PythonPath $ScriptPath @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Recovery tool exited with code $LASTEXITCODE"
    }
}

function Invoke-HistoryRecovery([string[]]$Arguments) {
    if (-not (Test-Path -LiteralPath $HistoryRecoveryPath)) {
        throw "History recovery script not found: $HistoryRecoveryPath"
    }
    $PythonPath = Get-PythonPath
    & $PythonPath $HistoryRecoveryPath @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "History recovery tool exited with code $LASTEXITCODE"
    }
}

function Disable-LegacyStartup {
    $Stopped = Stop-LegacyProcesses
    if (Test-Path -LiteralPath $ShortcutPath) {
        Remove-Item -LiteralPath $ShortcutPath -Force
    }
    Write-Output "Safe/legacy auto-sync disabled. Stopped processes: $Stopped"
}

function Assert-SafeGeneratedPath([string]$Path) {
    $ResolvedRoot = [IO.Path]::GetFullPath($CodexRoot).TrimEnd('\') + '\'
    $ResolvedPath = [IO.Path]::GetFullPath($Path)
    if (-not $ResolvedPath.StartsWith($ResolvedRoot, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing to remove path outside CODEX_HOME: $ResolvedPath"
    }
}

switch ($Action) {
    'Status' {
        $Processes = @(Get-LegacyProcesses)
        [pscustomobject]@{
            ToolVersion = (& (Get-PythonPath) $ScriptPath --version 2>&1 | Out-String).Trim()
            ScriptInstalled = Test-Path -LiteralPath $ScriptPath
            LegacyStartupShortcut = Test-Path -LiteralPath $ShortcutPath
            LegacyWatcherRunning = $Processes.Count -gt 0
            SafeAutoSyncEnabled = Test-Path -LiteralPath $ShortcutPath
            SafeAutoSyncLog = $AutoSyncLogPath
            ProcessIds = ($Processes.ProcessId -join ',')
            RecoveryBackupPath = $BackupPath
        }
        Invoke-RecoveryTool @('--audit')
    }
    'Audit' {
        Invoke-RecoveryTool @('--audit')
    }
    'Plan' {
        Invoke-RecoveryTool @('--repair')
    }
    'Repair' {
        Invoke-RecoveryTool @('--repair', '--apply')
    }
    'ProviderPlan' {
        Invoke-RecoveryTool @('--provider-sync')
    }
    'ProviderSync' {
        Invoke-RecoveryTool @('--provider-sync', '--apply')
    }
    'ProjectPlan' {
        Invoke-RecoveryTool @('--restore-projects')
    }
    'ProjectRestore' {
        Invoke-RecoveryTool @('--restore-projects', '--apply')
    }
    'HistoryPlan' {
        Invoke-HistoryRecovery @()
    }
    'HistoryRecover' {
        Invoke-HistoryRecovery @('--apply')
    }
    'FullPlan' {
        Invoke-HistoryRecovery @()
    }
    'FullRepair' {
        Invoke-HistoryRecovery @('--apply')
    }
    'Backup' {
        Invoke-RecoveryTool @('--backup')
    }
    'SelfTest' {
        Invoke-RecoveryTool @('--self-test')
        Invoke-HistoryRecovery @('--self-test')
        & (Get-PythonPath) -m py_compile $ProviderSwitchBridgePath
        & (Get-PythonPath) $ProviderSwitchBridgePath --self-test
        & (Get-PythonPath) $ProviderSwitchBridgePath --once
    }
    'SwitchSyncStatus' {
        Show-ProviderSwitchBridgeStatus
    }
    'SwitchSyncEnable' {
        Enable-ProviderSwitchBridge
    }
    'SwitchSyncDisable' {
        Disable-ProviderSwitchBridge
    }
    'Once' {
        Write-Warning 'Once is retained for compatibility and now performs a dry-run repair plan only.'
        Invoke-RecoveryTool @('--repair')
    }
    'Start' {
        Start-SafeWatcher
    }
    'Enable' {
        Enable-SafeStartup
    }
    'Stop' {
        $Stopped = Stop-LegacyProcesses
        Write-Output "Stopped legacy watcher processes: $Stopped. Startup shortcut was not changed."
    }
    'Disable' {
        Disable-LegacyStartup
    }
    'Uninstall' {
        Disable-ProviderSwitchBridge
        Disable-LegacyStartup
        foreach ($InstalledTool in @($ScriptPath, $HistoryRecoveryPath, $ProviderSwitchBridgePath, $PythonMarkerPath)) {
            if (Test-Path -LiteralPath $InstalledTool) {
                Remove-Item -LiteralPath $InstalledTool -Force
            }
        }
        if ($RemoveGeneratedData) {
            foreach ($Path in @($BackupPath, $LegacyBackupPath)) {
                Assert-SafeGeneratedPath $Path
                if (Test-Path -LiteralPath $Path) {
                    Remove-Item -LiteralPath $Path -Recurse -Force
                }
            }
        }
        Write-Output 'Uninstalled. This control script and legacy source backup were retained.'
    }
}
