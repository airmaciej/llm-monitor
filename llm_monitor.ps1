# llm_monitor.ps1 — bootstrap for the LLM communication web dashboard.
# Author: maciej@gmx.net
#
# What it does:
#   1. relaunches itself elevated (one UAC prompt) — needed to read HWiNFO
#      Shared Memory (real CPU power); declining the prompt is fine, the
#      monitor then just shows CPU power as an estimate,
#   2. downloads the OFFICIAL embeddable Python (zip from python.org)
#      into %LOCALAPPDATA%\llm_monitor — no installation, no registry,
#   3. extracts it once (cached for later runs),
#   4. runs app.py from this folder; the dashboard opens in your browser.
#
# Third-party deps (psutil, pynvml) are bundled in .\lib — nothing else
# is downloaded.
#
# Run:  right-click -> "Run with PowerShell"
#   or: powershell -ExecutionPolicy Bypass -File llm_monitor.ps1

$ErrorActionPreference = "Stop"

# --- elevation -------------------------------------------------------------
# HWiNFO publishes its Shared Memory (real CPU package power) with an
# admin-only DACL, so reading it requires the monitor to run elevated.
# Relaunch ourselves as administrator (one UAC prompt). If the prompt is
# declined we continue WITHOUT admin — everything still works, CPU power
# just shows as an estimate.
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

# convenience: --ascii launches the terminal GUI instead of the web
# dashboard (same flag as llm_monitor.sh on Linux)
$ScriptName = "app.py"
if ($args -contains "--ascii") {
    $ScriptName = "ascii_app.py"
    $args = @($args | Where-Object { $_ -ne "--ascii" })
}
& $PyExe (Join-Path $PSScriptRoot $ScriptName) @args