# Hermes Claude CLI Proxy Launcher
# Sets UTF-8 encoding and runs the proxy

# Set UTF-8 to avoid cp1252 crashes on Windows
$env:PYTHONIOENCODING = "utf-8"

# Get the directory where this script lives
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path

# Find Python in the Hermes venv or system
$pythonPath = $null

# Prefer the Hermes install venv python: a guaranteed real Python at a fixed
# path, resolvable even from a -NoProfile logon Scheduled Task where the system
# PATH may only expose the Windows Store python.exe stub (which can't run the
# proxy). The proxy is stdlib-only, so any Python 3 works.
$hermesHome = if ($env:HERMES_HOME) { $env:HERMES_HOME } else { "$env:LOCALAPPDATA\hermes" }
$installVenvPy = Join-Path $hermesHome "hermes-agent\venv\Scripts\python.exe"

if (Test-Path $installVenvPy) {
    $pythonPath = $installVenvPy
} elseif (Test-Path "$env:USERPROFILE\.hermes\venv\Scripts\python.exe") {
    $pythonPath = "$env:USERPROFILE\.hermes\venv\Scripts\python.exe"
} elseif (Test-Path "$env:USERPROFILE\.hermes\venv\bin\python") {
    $pythonPath = "$env:USERPROFILE\.hermes\venv\bin\python"
} else {
    # Fall back to system Python
    $pythonPath = (Get-Command python -ErrorAction SilentlyContinue).Source
}

if (-not $pythonPath) {
    Write-Error "Python not found. Install Python or ensure Hermes venv is set up."
    exit 1
}

Write-Host "Using Python: $pythonPath"
Write-Host "Starting Claude CLI Proxy..."
Write-Host "Proxy listens on http://127.0.0.1:3333"
Write-Host "Press Ctrl+C to stop"
Write-Host ""

# Allow overrides via environment variables
$port = $env:CLAUDE_PROXY_PORT -or "3333"
$key = $env:CLAUDE_PROXY_KEY -or ""

if ($key) {
    Write-Host "Bearer auth enabled with key: $($key.Substring(0, 10))..."
}

# Run the proxy. The proxy writes all its log() output to stderr; redirect that
# straight to proxy.log (raw text, no PowerShell error-record wrapping) so both
# manual runs and the hidden Scheduled Task instance leave a clean, readable log.
& $pythonPath "$scriptDir\claude_cli_proxy.py" 2> "$scriptDir\proxy.log"
