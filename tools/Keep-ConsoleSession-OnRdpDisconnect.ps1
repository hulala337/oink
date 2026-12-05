<#
.SYNOPSIS
    Disconnects an active Remote Desktop (RDP) session on Windows Server while keeping the local console desktop unlocked and active for Oink.
.DESCRIPTION
    Closing a standard RDP window detaches the user's desktop session, causing Windows to suspend interactive display/input hooks until unlocked locally.
    Running this script uses `tscon.exe <SessionId> /dest:console` to transfer the session seamlessly back to the active console so Oink continues sharing keyboard, mouse, clipboard, and audio uninterrupted.
#>
[CmdletBinding()]
param(
    [switch]$CreateDesktopShortcut
)

$ErrorActionPreference = 'Stop'

if ($CreateDesktopShortcut) {
    $desktop = [Environment]::GetFolderPath('Desktop')
    $lnkPath = Join-Path $desktop 'Disconnect RDP (Keep Oink Active).lnk'
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($lnkPath)
    $shortcut.TargetPath = 'powershell.exe'
    $shortcut.Arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`""
    $shortcut.WorkingDirectory = $PSScriptRoot
    $shortcut.IconLocation = "$env:SystemRoot\System32\shell32.dll,27"
    $shortcut.Description = 'Transfer RDP session to Console so Oink stays active'
    $shortcut.Save()
    Write-Host "Created desktop shortcut: $lnkPath" -ForegroundColor Green
    exit 0
}

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Start-Process -FilePath 'powershell.exe' -Verb RunAs -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', "`"$PSCommandPath`"")
    exit 0
}

$sessionId = (Get-Process -Id $PID).SessionId
$tscon = Join-Path $env:SystemRoot 'System32\tscon.exe'
if (-not (Test-Path -LiteralPath $tscon)) {
    throw "tscon.exe not found at $tscon."
}

Write-Host "Transferring session $sessionId back to Console so Oink stays active..." -ForegroundColor Cyan
& $tscon $sessionId /dest:console
