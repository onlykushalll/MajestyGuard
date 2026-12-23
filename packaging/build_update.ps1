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
$compiler = Get-Command ISCC.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
$iscc = if ($compiler) { $compiler.Path } else { "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe" }
if (-not (Test-Path -LiteralPath $iscc -PathType Leaf)) { throw 'Inno Setup 6 compiler not found.' }
$out = [IO.Path]::GetFullPath($OutputDir)
if (Test-Path -LiteralPath $out) { throw 'Use a fresh output directory.' }
$stage = Join-Path $out 'payload'
$manifest = Join-Path $out 'reuse.sha256'
$json = & $PythonPath (Join-Path $PSScriptRoot 'stage_update.py') $PreviousBundle $CurrentBundle $stage --manifest $manifest
if ($LASTEXITCODE -ne 0) { throw 'Could not stage the update. Use the full installer.' }
$delta = ($json -join [Environment]::NewLine) | ConvertFrom-Json
$base = $delta.base_executables
$brandIcon = Join-Path $out 'majestyguard.ico'
& $PythonPath (Join-Path $PSScriptRoot '..\tools\render_brand_icon.py') $brandIcon
if ($LASTEXITCODE -ne 0) { throw 'Could not render the update icon.' }
$compileArgs = @(
    "/DReuseManifest=$manifest",
    "/DBrandIcon=$brandIcon",
    "/O$out", "/FMajestyGuard-Update-from-$FromVersion", "/DBundleRoot=$stage", "/DPatchFromVersion=$FromVersion",
    "/DPatchCenterSHA256=$($base.'MajestyGuard/MajestyGuard.exe')",
    "/DPatchDaemonSHA256=$($base.'MajestyGuardDaemon/MajestyGuardDaemon.exe')",
    "/DPatchUI_SHA256=$($base.'MajestyGuardUI/MajestyGuardUI.exe')",
    (Join-Path $PSScriptRoot 'MajestyGuard.iss')
)
& $iscc @compileArgs
if ($LASTEXITCODE -ne 0) { throw 'Could not compile the update.' }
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
