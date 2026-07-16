param(
    [ValidateSet('Status', 'Start', 'Stop', 'Once', 'Enable', 'Disable', 'Uninstall')]
    [string]$Action = 'Status',
    [switch]$RemoveGeneratedData
)

$ErrorActionPreference = 'Stop'
$CodexHome = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }
$ScriptPath = Join-Path $CodexHome 'tools\provider_catalog_sync.py'
$PythonMarkerPath = Join-Path $CodexHome 'tools\provider_catalog_sync_pythonw.txt'
$InstalledReadmePath = Join-Path $CodexHome 'tools\provider_catalog_sync_README.md'
$StartupPath = [Environment]::GetFolderPath('Startup')
$ShortcutPath = Join-Path $StartupPath 'Codex Provider Catalog Sync.lnk'
$LogPath = Join-Path $CodexHome 'logs\provider-catalog-sync.log'
$BackupPath = Join-Path $CodexHome 'backups_state\provider-catalog-sync'

function Resolve-Pythonw {
    if (Test-Path -LiteralPath $PythonMarkerPath) {
        $Saved = (Get-Content -LiteralPath $PythonMarkerPath -Raw).Trim()
        if ($Saved -and (Test-Path -LiteralPath $Saved)) {
            return $Saved
        }
    }
    $Command = Get-Command pythonw.exe -ErrorAction SilentlyContinue
    if ($Command) {
        return $Command.Source
    }
    $Root = Join-Path $env:LOCALAPPDATA 'Programs\Python'
    if (Test-Path -LiteralPath $Root) {
        $Candidate = Get-ChildItem -LiteralPath $Root -Directory -Filter 'Python*' |
            Sort-Object Name -Descending |
            ForEach-Object { Join-Path $_.FullName 'pythonw.exe' } |
            Where-Object { Test-Path -LiteralPath $_ } |
            Select-Object -First 1
        if ($Candidate) {
            return $Candidate
        }
    }
    throw 'pythonw.exe was not found. Install Python 3.11 or newer first.'
}

function Resolve-Python {
    $Command = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($Command) {
        return $Command.Source
    }
    $Pythonw = Resolve-Pythonw
    $Python = Join-Path (Split-Path -Parent $Pythonw) 'python.exe'
    if (Test-Path -LiteralPath $Python) {
        return $Python
    }
    throw 'python.exe was not found. Install Python 3.11 or newer first.'
}

function Get-SyncProcesses {
    Get-CimInstance Win32_Process | Where-Object {
        $_.Name -in @('python.exe', 'pythonw.exe') -and
        $_.CommandLine -and
        $_.CommandLine.IndexOf($ScriptPath, [StringComparison]::OrdinalIgnoreCase) -ge 0
    }
}

function Stop-SyncProcess {
    $Processes = @(Get-SyncProcesses)
    foreach ($Process in $Processes) {
        Stop-Process -Id $Process.ProcessId -Force
    }
    return $Processes.Count
}

function Start-SyncProcess {
    if (@(Get-SyncProcesses).Count -gt 0) {
        return
    }
    if (-not (Test-Path -LiteralPath $ScriptPath)) {
        throw "Sync script not found: $ScriptPath"
    }
    $PythonwPath = Resolve-Pythonw
    Start-Process -FilePath $PythonwPath -ArgumentList ('"' + $ScriptPath + '"') `
        -WorkingDirectory (Split-Path -Parent $ScriptPath) -WindowStyle Hidden
}

function Enable-Startup {
    $PythonwPath = Resolve-Pythonw
    $Shell = New-Object -ComObject WScript.Shell
    $Shortcut = $Shell.CreateShortcut($ShortcutPath)
    $Shortcut.TargetPath = $PythonwPath
    $Shortcut.Arguments = '"' + $ScriptPath + '"'
    $Shortcut.WorkingDirectory = Split-Path -Parent $ScriptPath
    $Shortcut.Description = 'Keep Codex history visible after provider switches'
    $Shortcut.Save()
}

function Test-StartupEnabled {
    if (-not (Test-Path -LiteralPath $ShortcutPath)) {
        return $false
    }
    try {
        $Shell = New-Object -ComObject WScript.Shell
        $Shortcut = $Shell.CreateShortcut($ShortcutPath)
        return $Shortcut.Arguments.IndexOf($ScriptPath, [StringComparison]::OrdinalIgnoreCase) -ge 0
    } catch {
        return $false
    }
}

function Disable-Sync {
    $Stopped = Stop-SyncProcess
    if (Test-StartupEnabled) {
        Remove-Item -LiteralPath $ShortcutPath -Force
    }
    Write-Output "Disabled. Stopped processes: $Stopped"
}

function Assert-SafeGeneratedPath([string]$Path) {
    $ResolvedHome = [IO.Path]::GetFullPath($CodexHome).TrimEnd('\') + '\'
    $ResolvedPath = [IO.Path]::GetFullPath($Path)
    if (-not $ResolvedPath.StartsWith($ResolvedHome, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing to remove path outside CODEX_HOME: $ResolvedPath"
    }
}

switch ($Action) {
    'Status' {
        $Processes = @(Get-SyncProcesses)
        [pscustomobject]@{
            CodexHome = $CodexHome
            ScriptInstalled = Test-Path -LiteralPath $ScriptPath
            StartupEnabled = Test-StartupEnabled
            Running = $Processes.Count -gt 0
            ProcessIds = ($Processes.ProcessId -join ',')
            LogPath = $LogPath
            BackupPath = $BackupPath
        }
    }
    'Start' {
        Start-SyncProcess
        Start-Sleep -Milliseconds 500
        Write-Output "Started. Process IDs: $(@(Get-SyncProcesses).ProcessId -join ',')"
    }
    'Stop' {
        $Stopped = Stop-SyncProcess
        Write-Output "Stopped processes: $Stopped. Startup setting was not changed."
    }
    'Once' {
        if (-not (Test-Path -LiteralPath $ScriptPath)) {
            throw "Sync script not found: $ScriptPath"
        }
        $PythonPath = Resolve-Python
        & $PythonPath $ScriptPath --once
    }
    'Enable' {
        Enable-Startup
        Start-SyncProcess
        Write-Output 'Enabled startup and started the sync process.'
    }
    'Disable' {
        Disable-Sync
    }
    'Uninstall' {
        Disable-Sync
        foreach ($Path in @($ScriptPath, $PythonMarkerPath, $InstalledReadmePath)) {
            if (Test-Path -LiteralPath $Path) {
                Remove-Item -LiteralPath $Path -Force
            }
        }
        if ($RemoveGeneratedData) {
            foreach ($Path in @($LogPath, $BackupPath)) {
                Assert-SafeGeneratedPath $Path
                if (Test-Path -LiteralPath $Path) {
                    Remove-Item -LiteralPath $Path -Recurse -Force
                }
            }
        }
        Write-Output 'Uninstalled. This control script and recovery data were retained.'
    }
}
