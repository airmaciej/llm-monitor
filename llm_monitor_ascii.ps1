# llm_monitor_ascii.ps1 — bootstrap for the ASCII/terminal LLM dashboard.
# Author: maciej@gmx.net
#
# Same as llm_monitor.ps1, but launches the terminal (rich) GUI instead
# of the web dashboard. No web server, no browser. Self-elevates (one UAC
# prompt) so HWiNFO Shared Memory (real CPU power) can be read; declining
# is fine — CPU power then shows as an estimate.
#
# Run:  right-click -> "Run with PowerShell"
#   or: powershell -ExecutionPolicy Bypass -File llm_monitor_ascii.ps1

$ErrorActionPreference = "Stop"

# --- elevation (see llm_monitor.ps1 for details) ----------------------------
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
           ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    try {
        $relaunch = @("-NoProfile", "-ExecutionPolicy", "Bypass",
                      "-File", "`"$PSCommandPath`"") + $args
        Start-Process -FilePath "powershell.exe" -ArgumentList $relaunch -Verb RunAs
        exit
    } catch {
        Write-Host "Elevation declined — continuing without admin rights"
        Write-Host "(HWiNFO real CPU power will show as an estimate.)"
    }
}

$PythonVersion = "3.13.7"
$InstallDir = Join-Path $env:LOCALAPPDATA "llm_monitor\python$PythonVersion"
$PyExe = Join-Path $InstallDir "python.exe"

if (-not (Test-Path $PyExe)) {
    $zipUrl = "https://www.python.org/ftp/python/$PythonVersion/python-$PythonVersion-embed-amd64.zip"
    $zipPath = Join-Path $env:TEMP "python-embed-$PythonVersion.zip"
    Write-Host "Downloading embeddable Python $PythonVersion (once) ..."
    Write-Host "  $zipUrl"
    Invoke-WebRequest -UseBasicParsing -Uri $zipUrl -OutFile $zipPath
    Write-Host "Extracting to $InstallDir ..."
    New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
    Expand-Archive -Path $zipPath -DestinationPath $InstallDir -Force
    Remove-Item $zipPath -ErrorAction SilentlyContinue
}

$env:PYTHONIOENCODING = "utf-8"
& $PyExe (Join-Path $PSScriptRoot "ascii_app.py") @args