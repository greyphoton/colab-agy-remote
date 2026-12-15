<#
.SYNOPSIS
    Generate a base64-encoded rclone.conf (`RCLONE_CONFIG_B64`) for YOUR personal Google Drive,
    so a Google Colab Pro session running on ANOTHER Google account syncs directly to YOUR Drive.

.EXAMPLES
    # Standard setup (full Google Drive access, lets you also upload/browse files in Drive web UI):
    .\local\setup_rclone.ps1

    # Restricted to a specific folder ID inside your personal Drive:
    .\local\setup_rclone.ps1 -RootFolderId "1AbCdEfGhIjKlMnOpQrStUvWxYz"

    # Strict isolated scope (`drive.file` — token can ONLY access files created by rclone itself,
    # physically locked out of all other files in your personal Google Drive):
    .\local\setup_rclone.ps1 -IsolatedScope
#>

param(
    [string]$RemoteName = "gdrive",
    [string]$RootFolderId = "",
    [switch]$IsolatedScope
)

$ErrorActionPreference = "Stop"

if (-not (Get-Command rclone -ErrorAction SilentlyContinue)) {
    Write-Host "rclone is not installed on this PC." -ForegroundColor Yellow
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        Write-Host "Installing rclone via winget..." -ForegroundColor Cyan
        & winget install -e --id Rclone.Rclone
        Write-Host "Please reopen PowerShell if 'rclone' is not yet on PATH, then re-run this script." -ForegroundColor Yellow
    } else {
        Write-Host "Download rclone from https://rclone.org/downloads/ and add it to PATH." -ForegroundColor Yellow
    }
    exit 1
}

$scope = if ($IsolatedScope) { "drive.file" } else { "drive" }
$tmpConf = Join-Path $env:TEMP ("colab-agy-rclone-" + [Guid]::NewGuid().ToString("N") + ".conf")

try {
    Write-Host ""
    Write-Host "========================================================================" -ForegroundColor Cyan
    Write-Host "  Personal Google Drive Authorization for Colab (rclone)" -ForegroundColor Cyan
    Write-Host "========================================================================" -ForegroundColor Cyan
    Write-Host "  A browser window will open. Sign in with YOUR PERSONAL Google account" -ForegroundColor White
    Write-Host "  (the Google Drive you want to store your Colab session & files in)." -ForegroundColor White
    Write-Host "  Scope: $scope" -ForegroundColor Gray
    Write-Host ""

    $argsList = @("--config", $tmpConf, "config", "create", $RemoteName, "drive", "scope=$scope")
    if ($RootFolderId) {
        $argsList += "root_folder_id=$RootFolderId"
    }

    & rclone @argsList
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $tmpConf)) {
        throw "rclone authorization failed."
    }

    $rawText = Get-Content -Path $tmpConf -Raw -Encoding UTF8
    $b64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($rawText))

    try {
        Set-Clipboard -Value $b64
        $copied = $true
    } catch {
        $copied = $false
    }

    Write-Host ""
    Write-Host "SUCCESS! Your RCLONE_CONFIG_B64 value is ready." -ForegroundColor Green
    if ($copied) {
        Write-Host "It has been COPIED to your clipboard automatically!" -ForegroundColor Green
    } else {
        Write-Host "Copy this value:" -ForegroundColor Yellow
        Write-Host $b64
    }
    Write-Host ""
    Write-Host "Next step in Google Colab (on the Pro account):" -ForegroundColor Cyan
    Write-Host "  1. Open Secrets (key icon on the left sidebar)." -ForegroundColor White
    Write-Host "  2. Click '+ Add new secret'." -ForegroundColor White
    Write-Host "  3. Name : RCLONE_CONFIG_B64" -ForegroundColor White
    Write-Host "  4. Value: Paste from clipboard (Ctrl+V)" -ForegroundColor White
    Write-Host "  5. Enable 'Notebook access' toggle, then Run All!" -ForegroundColor White
    Write-Host ""
} finally {
    if (Test-Path $tmpConf) {
        Remove-Item -Path $tmpConf -Force -ErrorAction SilentlyContinue
    }
}
