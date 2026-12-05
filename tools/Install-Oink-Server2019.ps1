<#
.SYNOPSIS
    One-click prerequisite setup and MSI installer for Oink on Windows Server 2019+ (Desktop Experience) and Windows 10/11.
.DESCRIPTION
    1. Auto-elevates to Administrator if needed.
    2. Verifies x64 OS, Build >= 17763, and Desktop Experience (not Server Core).
    3. Optionally imports Oink-Fork-CodeSigning.cer into LocalMachine\Root & TrustedPublisher to avoid SmartScreen/UAC warnings.
    4. Installs Microsoft Edge WebView2 Evergreen Runtime (machine-wide) if missing.
    5. Sets Windows Audio (Audiosrv & AudioEndpointBuilder) to Automatic and starts them.
    6. Installs or upgrades Oink from a local Oink-*.msi or downloads the latest release from hulala337/oink, verifying SHA-256.
#>
[CmdletBinding()]
param(
    [string]$Repository = 'hulala337/oink',
    [string]$MsiPath = '',
    [switch]$SkipCertImport,
    [switch]$SkipAudioService,
    [switch]$Quiet
)

$ErrorActionPreference = 'Stop'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host 'Elevating to Administrator...' -ForegroundColor Cyan
    $argList = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', "`"$PSCommandPath`"", '-Repository', "`"$Repository`"")
    if ($MsiPath) { $argList += @('-MsiPath', "`"$MsiPath`"") }
    if ($SkipCertImport) { $argList += '-SkipCertImport' }
    if ($SkipAudioService) { $argList += '-SkipAudioService' }
    if ($Quiet) { $argList += '-Quiet' }
    Start-Process -FilePath 'powershell.exe' -Verb RunAs -ArgumentList $argList
    exit 0
}

Write-Host '=== Oink Setup Helper for Windows Server 2019+ ===' -ForegroundColor Cyan

# 1. Verify OS architecture, build, and Desktop Experience
if (-not [Environment]::Is64BitOperatingSystem) {
    throw 'Oink requires a 64-bit (x64) Windows operating system.'
}
$cv = Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion'
$build = [int]$cv.CurrentBuildNumber
$installType = [string]$cv.InstallationType
Write-Host "Detected OS: $($cv.ProductName) (Build $build, InstallationType=$installType)"
if ($build -lt 17763) {
    throw "Windows build 17763 (Windows Server 2019 / Windows 10 1809) or later is required; current build is $build."
}
if ($installType -eq 'Server Core') {
    throw 'Windows Server Core has no desktop shell and is not supported. Please use Windows Server with Desktop Experience.'
}

$workDir = Join-Path $env:TEMP 'oink-server2019-setup'
New-Item -ItemType Directory -Force -Path $workDir | Out-Null

# 2. Fetch latest release metadata if local MSI is not supplied
$release = $null
function Get-LatestRelease {
    if (-not $script:release) {
        $url = "https://api.github.com/repos/$Repository/releases/latest"
        Write-Host "Querying latest release from $url ..."
        $script:release = Invoke-RestMethod -Uri $url -Headers @{ 'User-Agent' = 'Oink-Server2019-Installer' }
    }
    return $script:release
}

# 3. Import fork self-signed certificate if available (eliminates UAC/SmartScreen Unknown Publisher prompt)
if (-not $SkipCertImport) {
    $cerPath = Join-Path $PSScriptRoot 'Oink-Fork-CodeSigning.cer'
    if (-not (Test-Path -LiteralPath $cerPath)) {
        try {
            $rel = Get-LatestRelease
            $cerAsset = $rel.assets | Where-Object { $_.name -eq 'Oink-Fork-CodeSigning.cer' } | Select-Object -First 1
            if ($cerAsset) {
                $cerPath = Join-Path $workDir 'Oink-Fork-CodeSigning.cer'
                Invoke-WebRequest -Uri $cerAsset.browser_download_url -OutFile $cerPath -UseBasicParsing
            }
        } catch {
            Write-Warning "Could not query remote certificate asset ($($_.Exception.Message)); continuing."
        }
    }
    if (Test-Path -LiteralPath $cerPath) {
        Write-Host 'Importing fork code-signing certificate into LocalMachine Root & TrustedPublisher...' -ForegroundColor Cyan
        Import-Certificate -FilePath $cerPath -CertStoreLocation 'Cert:\LocalMachine\Root' | Out-Null
        Import-Certificate -FilePath $cerPath -CertStoreLocation 'Cert:\LocalMachine\TrustedPublisher' | Out-Null
        Write-Host 'Code-signing certificate imported.' -ForegroundColor Green
    }
}

# 4. Ensure machine-wide Microsoft Edge WebView2 Evergreen Runtime is installed
$wv2Key = 'HKLM:\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}'
$wv2Ver = $null
if (Test-Path $wv2Key) {
    $wv2Ver = (Get-ItemProperty $wv2Key -ErrorAction SilentlyContinue).pv
}
if (-not $wv2Ver -or $wv2Ver -eq '0.0.0.0') {
    Write-Host 'WebView2 Evergreen Runtime not found; downloading and installing machine-wide...' -ForegroundColor Yellow
    $wv2Installer = Join-Path $workDir 'MicrosoftEdgeWebview2Setup.exe'
    Invoke-WebRequest -Uri 'https://go.microsoft.com/fwlink/p/?LinkId=2124703' -OutFile $wv2Installer -UseBasicParsing
    $proc = Start-Process -FilePath $wv2Installer -ArgumentList '/silent', '/install' -Wait -PassThru
    if ($proc.ExitCode -ne 0) {
        throw "WebView2 installation failed with exit code $($proc.ExitCode)."
    }
    Write-Host 'WebView2 Evergreen Runtime installed successfully.' -ForegroundColor Green
} else {
    Write-Host "WebView2 Evergreen Runtime already installed (v$wv2Ver)." -ForegroundColor Green
}

# 5. Ensure Windows Audio services are enabled and running (Server 2019 disables/stops Audiosrv by default)
if (-not $SkipAudioService) {
    foreach ($svcName in @('AudioEndpointBuilder', 'Audiosrv')) {
        $svc = Get-Service -Name $svcName -ErrorAction SilentlyContinue
        if ($svc) {
            if ($svc.StartType -eq 'Disabled' -or $svc.StartType -eq 'Manual') {
                Set-Service -Name $svcName -StartupType Automatic
            }
            if ($svc.Status -ne 'Running') {
                Start-Service -Name $svcName
                Write-Host "Started service: $svcName" -ForegroundColor Green
            }
        }
    }
}

# 5b. Ensure Windows Cloud Files filter driver (cldflt) is running if available (used for instant cross-OS file drag/paste)
$cldSvc = Get-Service -Name 'cldflt' -ErrorAction SilentlyContinue
if ($cldSvc -and $cldSvc.Status -ne 'Running') {
    try {
        & sc.exe config cldflt start= system | Out-Null
        Start-Service -Name 'cldflt' -ErrorAction Stop
        Write-Host 'Started Cloud Files filter driver (cldflt) for cross-device file paste/drag.' -ForegroundColor Green
    } catch {
        Write-Host 'Note: cldflt driver not active on this volume; Oink will automatically use staged CF_HDROP fallback.' -ForegroundColor Yellow
    }
}

# 6. Locate or download Oink MSI and verify SHA-256
$targetMsi = $null
if ($MsiPath -and (Test-Path -LiteralPath $MsiPath)) {
    $targetMsi = (Resolve-Path -LiteralPath $MsiPath).Path
} else {
    $localMsi = Get-ChildItem -LiteralPath $PSScriptRoot -Filter 'Oink-*-windows-x64.msi' -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if ($localMsi) {
        $targetMsi = $localMsi.FullName
    }
}

if (-not $targetMsi) {
    $rel = Get-LatestRelease
    $msiAsset = $rel.assets | Where-Object { $_.name -like 'Oink-*-windows-x64.msi' } | Select-Object -First 1
    if (-not $msiAsset) {
        throw "No Windows x64 MSI asset found in latest release $($rel.tag_name)."
    }
    $targetMsi = Join-Path $workDir $msiAsset.name
    Write-Host "Downloading $($msiAsset.name) ($(([math]::Round($msiAsset.size / 1MB, 1))) MB)..." -ForegroundColor Cyan
    Invoke-WebRequest -Uri $msiAsset.browser_download_url -OutFile $targetMsi -UseBasicParsing

    $sumsAsset = $rel.assets | Where-Object { $_.name -eq 'SHA256SUMS' } | Select-Object -First 1
    if ($sumsAsset) {
        $sumsPath = Join-Path $workDir 'SHA256SUMS'
        Invoke-WebRequest -Uri $sumsAsset.browser_download_url -OutFile $sumsPath -UseBasicParsing
        $expectedLine = Get-Content -LiteralPath $sumsPath | Where-Object { $_ -match [regex]::Escape($msiAsset.name) } | Select-Object -First 1
        if ($expectedLine) {
            $expectedHash = ($expectedLine -split '\s+')[0].ToLowerInvariant()
            $actualHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $targetMsi).Hash.ToLowerInvariant()
            if ($actualHash -ne $expectedHash) {
                throw "SHA-256 mismatch for $($msiAsset.name)! Expected $expectedHash, got $actualHash."
            }
            Write-Host "SHA-256 verified: $actualHash" -ForegroundColor Green
        }
    }
}

# 7. Launch MSI installer
$msiArgs = @('/i', "`"$targetMsi`"")
if ($Quiet) {
    $msiArgs += @('/qn', '/norestart')
}
Write-Host "Launching Windows Installer for $targetMsi ..." -ForegroundColor Cyan
$installProc = Start-Process -FilePath 'msiexec.exe' -ArgumentList $msiArgs -Wait -PassThru
if ($installProc.ExitCode -notin @(0, 3010)) {
    throw "MSI installation exited with code $($installProc.ExitCode)."
}
Write-Host 'Oink installation completed successfully!' -ForegroundColor Green
