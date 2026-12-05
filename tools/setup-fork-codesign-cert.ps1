<#
.SYNOPSIS
    Generates or reuses a 10-year RSA-3072 Code Signing certificate for this Oink fork.
.DESCRIPTION
    - Private PFX (base64) and random password are saved ONLY outside the repository (never echoed to stdout).
    - Public DER certificate (.cer) is exported to tools\Oink-Fork-CodeSigning.cer for optional client trust import.
    - Temporary certificate in Cert:\CurrentUser\My is cleaned up immediately in a finally block.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory=$true)][string]$KeyOutDir,
    [string]$Subject = 'CN=hulala337 Oink Fork (Unofficial)',
    [switch]$ForceRotate
)

$ErrorActionPreference = 'Stop'
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path.TrimEnd('\')
$resolvedOut = [IO.Path]::GetFullPath($KeyOutDir).TrimEnd('\')
if ($resolvedOut.Equals($repoRoot, [StringComparison]::OrdinalIgnoreCase) -or $resolvedOut.StartsWith("$repoRoot\", [StringComparison]::OrdinalIgnoreCase)) {
    throw "KeyOutDir ($resolvedOut) must be outside the git repository ($repoRoot)."
}

New-Item -ItemType Directory -Force -Path $resolvedOut | Out-Null
$pfxB64Path = Join-Path $resolvedOut 'WINDOWS_CODESIGN_PFX_BASE64.txt'
$passPath = Join-Path $resolvedOut 'WINDOWS_CODESIGN_PASSWORD.txt'
$publicCerPath = Join-Path $PSScriptRoot 'Oink-Fork-CodeSigning.cer'

if ((Test-Path -LiteralPath $pfxB64Path) -and (Test-Path -LiteralPath $passPath) -and (Test-Path -LiteralPath $publicCerPath) -and -not $ForceRotate) {
    $existingCert = New-Object System.Security.Cryptography.X509Certificates.X509Certificate2($publicCerPath)
    Write-Host "Reusing existing fork code-signing certificate: Thumbprint=$($existingCert.Thumbprint), NotAfter=$($existingCert.NotAfter.ToString('u'))"
    exit 0
}

# Generate a cryptographically random 32-char password without printing it
$rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
$bytes = New-Object byte[] 24
$rng.GetBytes($bytes)
$plainPass = [Convert]::ToBase64String($bytes).Replace('+', 'A').Replace('/', 'B').TrimEnd('=')
$securePass = ConvertTo-SecureString -String $plainPass -Force -AsPlainText

$cert = $null
try {
    $cert = New-SelfSignedCertificate `
        -Type CodeSigningCert `
        -Subject $Subject `
        -KeyAlgorithm RSA `
        -KeyLength 3072 `
        -HashAlgorithm SHA256 `
        -KeyExportPolicy Exportable `
        -NotAfter (Get-Date).AddYears(10) `
        -CertStoreLocation 'Cert:\CurrentUser\My'

    $tmpPfx = Join-Path $resolvedOut 'temp-codesign.pfx'
    try {
        Export-PfxCertificate -Cert $cert -FilePath $tmpPfx -Password $securePass | Out-Null
        $pfxBytes = [IO.File]::ReadAllBytes($tmpPfx)
        [IO.File]::WriteAllText($pfxB64Path, [Convert]::ToBase64String($pfxBytes), [Text.Encoding]::ASCII)
        [IO.File]::WriteAllText($passPath, $plainPass, [Text.Encoding]::ASCII)
    } finally {
        Remove-Item -LiteralPath $tmpPfx -Force -ErrorAction SilentlyContinue
    }

    Export-Certificate -Cert $cert -FilePath $publicCerPath -Type CERT | Out-Null
    Write-Host "Generated fork code-signing certificate: Subject=$($cert.Subject), Thumbprint=$($cert.Thumbprint)"
    Write-Host "Public CER written to: $publicCerPath"
    Write-Host "Private PFX base64 & password saved outside repo in: $resolvedOut"
} finally {
    if ($cert -and (Test-Path "Cert:\CurrentUser\My\$($cert.Thumbprint)")) {
        Remove-Item -LiteralPath "Cert:\CurrentUser\My\$($cert.Thumbprint)" -Force -ErrorAction SilentlyContinue
    }
}
