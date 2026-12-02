param(
    [switch]$InstallStartup = $true,
    [string]$PythonwPath = ""
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$PolicyAudit = Join-Path $Root "daemon\mg_policy_audit.py"
$InstallStartupScript = Join-Path $PSScriptRoot "install_startup.ps1"

$env:MG_ENABLE_LOCK = "0"
$env:MG_IDLE_TIMEOUT = "60"
$env:MG_PASSIVE_FPS = "0"
$env:MG_OVERLAY_WATCHDOG = "1"
$env:MG_ENABLE_WHCDF_IPC = "0"
$env:MG_ENABLE_SERVICE_IPC = "0"
$env:MG_ADAFACE_FLIP_FUSION = "1"

function Resolve-SetupPython {
    param([string]$Override)
    $candidates = @()
    if ($Override) {
        $candidates += ($Override -replace "pythonw\.exe$", "python.exe")
        $candidates += $Override
    }
    if ($env:MG_PYTHONW) {
        $candidates += ($env:MG_PYTHONW -replace "pythonw\.exe$", "python.exe")
        $candidates += $env:MG_PYTHONW
    }
    $candidates += (Join-Path $Root ".venv\Scripts\python.exe")
    $cmd = Get-Command python.exe -CommandType Application -ErrorAction SilentlyContinue
    if ($cmd) { $candidates += $cmd.Source }

    foreach ($candidate in $candidates) {
        if (-not $candidate) { continue }
        $full = [System.IO.Path]::GetFullPath($candidate)
        if ($full.StartsWith("C:\tmp\", [System.StringComparison]::OrdinalIgnoreCase)) {
            continue
        }
        if (Test-Path -LiteralPath $full -PathType Leaf) {
            return (Resolve-Path -LiteralPath $full).Path
        }
    }
    throw "No trusted Python interpreter found for policy audit. Create .venv or pass -PythonwPath."
}

$PythonExe = Resolve-SetupPython $PythonwPath
& $PythonExe $PolicyAudit
if ($LASTEXITCODE -ne 0) {
    throw "Policy audit failed."
}

if ($InstallStartup) {
    & $InstallStartupScript -PythonwPath $PythonwPath
}

Write-Host "MajestyGuard user-space setup complete."
