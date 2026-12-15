<#
.SYNOPSIS
    One-click Windows helper to open your Colab bootstrap notebook or connect remotely to `agy`.

.EXAMPLES
    # Open the Colab notebook in your default browser to launch a new session:
    .\local\connect.ps1 -OpenColab -RepoSlug "your-user/colab-agy-remote"

    # Connect via Tailscale permanent hostname and attach directly to `agy-remote` tmux:
    .\local\connect.ps1 -Mode tailscale -HostName colab-agy

    # Connect via Cloudflare Quick/Named Tunnel hostname:
    .\local\connect.ps1 -Mode cloudflare -HostName "random-words.trycloudflare.com"

    # Connect via ngrok host:port:
    .\local\connect.ps1 -Mode ngrok -HostName "0.tcp.ngrok.io" -Port 12345
#>

param(
    [ValidateSet("tailscale", "cloudflare", "ngrok", "shell")]
    [string]$Mode = "tailscale",

    [string]$HostName = "colab-agy",
    [int]$Port = 22,
    [string]$User = "root",
    [switch]$NoAttach,
    [switch]$OpenColab,
    [string]$RepoSlug = "",
    [string]$Branch = "main"
)

if ($OpenColab) {
    if (-not $RepoSlug) {
        Write-Host "Please pass -RepoSlug 'YOUR_GITHUB_USER/colab-agy-remote'" -ForegroundColor Yellow
        exit 1
    }
    $colabUrl = "https://colab.research.google.com/github/$RepoSlug/blob/$Branch/notebooks/launch_session.ipynb"
    Write-Host "Opening Google Colab notebook: $colabUrl" -ForegroundColor Cyan
    Start-Process $colabUrl
    exit 0
}

$remoteCmd = if ($NoAttach) { "" } else { "agy-attach" }

switch ($Mode) {
    "tailscale" {
        if (Get-Command tailscale -ErrorAction SilentlyContinue) {
            Write-Host "Connecting via Tailscale SSH -> $User@$HostName ..." -ForegroundColor Green
            if ($remoteCmd) {
                & ssh -t "$User@$HostName" $remoteCmd
            } else {
                & ssh "$User@$HostName"
            }
        } else {
            Write-Host "Connecting via standard SSH -> $User@$HostName ..." -ForegroundColor Green
            if ($remoteCmd) {
                & ssh -t "$User@$HostName" $remoteCmd
            } else {
                & ssh "$User@$HostName"
            }
        }
    }
    "cloudflare" {
        if (-not (Get-Command cloudflared -ErrorAction SilentlyContinue)) {
            Write-Host "Error: 'cloudflared' is not installed on Windows." -ForegroundColor Red
            Write-Host "Install it with: winget install Cloudflare.cloudflared" -ForegroundColor Yellow
            exit 1
        }
        Write-Host "Connecting via Cloudflare Tunnel -> $User@$HostName ..." -ForegroundColor Green
        $proxy = "cloudflared access ssh --hostname %h"
        if ($remoteCmd) {
            & ssh -t -o "ProxyCommand=$proxy" "$User@$HostName" $remoteCmd
        } else {
            & ssh -o "ProxyCommand=$proxy" "$User@$HostName"
        }
    }
    "ngrok" {
        Write-Host "Connecting via ngrok -> $User@${HostName}:$Port ..." -ForegroundColor Green
        if ($remoteCmd) {
            & ssh -t -p $Port "$User@$HostName" $remoteCmd
        } else {
            & ssh -p $Port "$User@$HostName"
        }
    }
    "shell" {
        & ssh "$User@$HostName"
    }
}
