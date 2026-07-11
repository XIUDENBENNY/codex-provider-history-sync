param(
    [switch]$NoStartup
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$CodexHome = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }
$ToolsPath = Join-Path $CodexHome 'tools'

$Python = Get-Command python.exe -ErrorAction SilentlyContinue
if (-not $Python) {
    throw 'python.exe was not found. Install Python 3.11 or newer first.'
}
$VersionCheck = & $Python.Source -c "import sys; print(int(sys.version_info >= (3, 11)))"
if ($LASTEXITCODE -ne 0 -or $VersionCheck.Trim() -ne '1') {
    throw 'Python 3.11 or newer is required.'
}
$PythonwPath = (& $Python.Source -c "import pathlib,sys; print(pathlib.Path(sys.executable).with_name('pythonw.exe'))").Trim()
if (-not (Test-Path -LiteralPath $PythonwPath)) {
    throw "pythonw.exe was not found next to python.exe: $PythonwPath"
}

New-Item -ItemType Directory -Path $ToolsPath -Force | Out-Null
Copy-Item -LiteralPath (Join-Path $ProjectRoot 'provider_catalog_sync.py') `
    -Destination (Join-Path $ToolsPath 'provider_catalog_sync.py') -Force
Copy-Item -LiteralPath (Join-Path $ProjectRoot 'provider_catalog_sync_control.ps1') `
    -Destination (Join-Path $ToolsPath 'provider_catalog_sync_control.ps1') -Force
Copy-Item -LiteralPath (Join-Path $ProjectRoot 'README.md') `
    -Destination (Join-Path $ToolsPath 'provider_catalog_sync_README.md') -Force
Set-Content -LiteralPath (Join-Path $ToolsPath 'provider_catalog_sync_pythonw.txt') `
    -Value $PythonwPath -Encoding UTF8

& $Python.Source (Join-Path $ToolsPath 'provider_catalog_sync.py') --self-test
if ($LASTEXITCODE -ne 0) {
    throw 'Self-test failed. Startup was not enabled.'
}

$Control = Join-Path $ToolsPath 'provider_catalog_sync_control.ps1'
if ($NoStartup) {
    Write-Output "Installed without startup: $ToolsPath"
} else {
    & $Control -Action Enable
    Write-Output "Installed and started: $ToolsPath"
}
