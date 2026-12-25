[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$PythonPath,
    [Parameter(Mandatory)][string]$PreviousBundle,
    [Parameter(Mandatory)][string]$CurrentBundle,
    [Parameter(Mandatory)][string]$OutputDir,
    [Parameter(Mandatory)][ValidatePattern('^\d+\.\d+\.\d+$')][string]$FromVersion,
    [ValidatePattern('^[0-9A-Fa-f]{40}$')][string]$SigningCertificateThumbprint
)

$ErrorActionPreference = 'Stop'

function Invoke-Native {
    param(
        [Parameter(Mandatory)][string]$FilePath,
        [string[]]$Arguments = @(),
        [Parameter(Mandatory)][string]$FailureMessage
    )
    # In PowerShell 5.1, redirected native stderr becomes ErrorRecords and throws under Stop.
    $ErrorActionPreference = 'Continue'
    $global:LASTEXITCODE = $null
    $output = & $FilePath @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$FailureMessage (exit code $LASTEXITCODE)."
    }
    return $output
}

$recipePath = Join-Path $PSScriptRoot 'MajestyGuard.iss'
$recipeLines = Get-Content -LiteralPath $recipePath -Encoding UTF8
$versionLine = $recipeLines | Where-Object { $_ -match '^AppVersion=(.+)$' } | Select-Object -First 1
if (-not $versionLine) { throw "Could not read AppVersion from $recipePath." }
$targetVersion = ($versionLine -replace '^AppVersion=', '').Trim()
if ($FromVersion -eq $targetVersion) {
    throw "FromVersion ($FromVersion) must differ from target AppVersion ($targetVersion)."
}
$currentExe = Join-Path $CurrentBundle 'MajestyGuard\MajestyGuard.exe'
if (-not (Test-Path -LiteralPath $currentExe -PathType Leaf)) {
    throw "Missing Control Center executable in CurrentBundle: $currentExe"
}
$versionInfo = [System.Diagnostics.FileVersionInfo]::GetVersionInfo($currentExe)
$bundleVersion = if (-not [string]::IsNullOrWhiteSpace($versionInfo.ProductVersion)) {
    $versionInfo.ProductVersion.Trim()
} else {
    "$($versionInfo.FileVersion)".Trim()
}
if ($bundleVersion -ne $targetVersion) {
    throw "CurrentBundle version '$bundleVersion' does not match installer AppVersion '$targetVersion'."
}

$compiler = Get-Command ISCC.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
$iscc = if ($compiler) { $compiler.Path } else { "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe" }
if (-not (Test-Path -LiteralPath $iscc -PathType Leaf)) { throw 'Inno Setup 6 compiler not found.' }
$out = [IO.Path]::GetFullPath($OutputDir)
if (Test-Path -LiteralPath $out) { throw 'Use a fresh output directory.' }
$stage = Join-Path $out 'payload'
$manifest = Join-Path $out 'reuse.sha256'
$json = Invoke-Native -FilePath $PythonPath `
    -Arguments @((Join-Path $PSScriptRoot 'stage_update.py'), $PreviousBundle, $CurrentBundle, $stage, '--manifest', $manifest) `
    -FailureMessage 'Could not stage the update. Use the full installer.'
$delta = ($json -join [Environment]::NewLine) | ConvertFrom-Json
$base = $delta.base_executables
$brandIcon = Join-Path $out 'majestyguard.ico'
Invoke-Native -FilePath $PythonPath `
    -Arguments @((Join-Path $PSScriptRoot '..\tools\render_brand_icon.py'), $brandIcon) `
    -FailureMessage 'Could not render the update icon.' | Out-Null
$compileArgs = @(
    "/DReuseManifest=$manifest",
    "/DBrandIcon=$brandIcon",
    "/O$out", "/FMajestyGuard-Update-from-$FromVersion", "/DBundleRoot=$stage", "/DPatchFromVersion=$FromVersion",
    "/DPatchCenterSHA256=$($base.'MajestyGuard/MajestyGuard.exe')",
    "/DPatchDaemonSHA256=$($base.'MajestyGuardDaemon/MajestyGuardDaemon.exe')",
    "/DPatchUI_SHA256=$($base.'MajestyGuardUI/MajestyGuardUI.exe')",
    $recipePath
)
Invoke-Native -FilePath $iscc -Arguments $compileArgs -FailureMessage 'Could not compile the update.' | Out-Null
$installer = Join-Path $out "MajestyGuard-Update-from-$FromVersion.exe"
if ($SigningCertificateThumbprint) {
    $cert = Get-Item -LiteralPath "Cert:\CurrentUser\My\$SigningCertificateThumbprint"
    $sig = Set-AuthenticodeSignature -LiteralPath $installer -Certificate $cert -HashAlgorithm SHA256
    if ($sig.Status -ne 'Valid' -or $sig.SignerCertificate.Thumbprint -ne $cert.Thumbprint) {
        throw "Update signature verification failed: $($sig.Status)"
    }
}
Write-Host "Update files: $($delta.files -join ', ')"
Get-Item -LiteralPath $installer
Get-FileHash -LiteralPath $installer -Algorithm SHA256
