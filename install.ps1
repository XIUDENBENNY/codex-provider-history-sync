param(
    [switch]$NoStartup
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$CodexHome = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }
$ToolsPath = Join-Path $CodexHome 'tools'

function Find-CompatiblePython {
    $Candidates = @()
    $Launcher = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($Launcher) {
        $LaunchedPython = (& $Launcher.Source -3 -c "import sys; print(sys.executable)" 2>$null | Select-Object -Last 1)
        if ($LASTEXITCODE -eq 0 -and $LaunchedPython) {
            $Candidates += $LaunchedPython.Trim()
        }
    }
    $Candidates += @(Get-Command python.exe -All -ErrorAction SilentlyContinue | ForEach-Object Source)

    foreach ($Candidate in $Candidates | Select-Object -Unique) {
        if (-not (Test-Path -LiteralPath $Candidate)) {
            continue
        }
        $VersionCheck = (& $Candidate -c "import sys; print(int(sys.version_info >= (3, 11)))" 2>$null | Select-Object -Last 1)
        if ($LASTEXITCODE -eq 0 -and $VersionCheck -and $VersionCheck.Trim() -eq '1') {
            return $Candidate
        }
    }
    throw 'Python 3.11 or newer was not found.'
}

$PythonPath = Find-CompatiblePython
$PythonwPath = (& $PythonPath -c "import pathlib,sys; print(pathlib.Path(sys.executable).with_name('pythonw.exe'))").Trim()
if (-not (Test-Path -LiteralPath $PythonwPath)) {
    throw "pythonw.exe was not found next to python.exe: $PythonwPath"
}

New-Item -ItemType Directory -Path $ToolsPath -Force | Out-Null
Copy-Item -LiteralPath (Join-Path $ProjectRoot 'provider_catalog_sync.py') `
    -Destination (Join-Path $ToolsPath 'provider_catalog_sync.py') -Force
Copy-Item -LiteralPath (Join-Path $ProjectRoot 'provider_catalog_sync_control.ps1') `
    -Destination (Join-Path $ToolsPath 'provider_catalog_sync_control.ps1') -Force
Copy-Item -LiteralPath (Join-Path $ProjectRoot 'codex_history_recovery.py') `
    -Destination (Join-Path $ToolsPath 'codex_history_recovery.py') -Force
Copy-Item -LiteralPath (Join-Path $ProjectRoot 'codex_provider_switch_bridge.py') `
    -Destination (Join-Path $ToolsPath 'codex_provider_switch_bridge.py') -Force
Copy-Item -LiteralPath (Join-Path $ProjectRoot 'README.md') `
    -Destination (Join-Path $ToolsPath 'provider_catalog_sync_README.md') -Force
Set-Content -LiteralPath (Join-Path $ToolsPath 'provider_catalog_sync_pythonw.txt') `
    -Value $PythonwPath -Encoding UTF8

& $PythonPath (Join-Path $ToolsPath 'provider_catalog_sync.py') --self-test
if ($LASTEXITCODE -ne 0) {
    throw 'Provider catalog self-test failed. Startup was not enabled.'
}
& $PythonPath (Join-Path $ToolsPath 'codex_history_recovery.py') --self-test
if ($LASTEXITCODE -ne 0) {
    throw 'History recovery self-test failed. Startup was not enabled.'
}
& $PythonPath (Join-Path $ToolsPath 'codex_provider_switch_bridge.py') --self-test
if ($LASTEXITCODE -ne 0) {
    throw 'Provider switch bridge self-test failed. Startup was not enabled.'
}

$Control = Join-Path $ToolsPath 'provider_catalog_sync_control.ps1'
if ($NoStartup) {
    Write-Output "Installed without startup: $ToolsPath"
} else {
    & $Control -Action Enable
    Write-Output "Installed and started: $ToolsPath"
}
