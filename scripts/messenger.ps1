param(
    [string]$Server = "http://127.0.0.1:8080",
    [string]$Python = ""
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$oldServer = $env:MESSENGER_SERVER
$oldPythonPath = $env:PYTHONPATH
Push-Location -LiteralPath $root
try {
    $env:MESSENGER_SERVER = $Server
    $env:PYTHONPATH = Join-Path $root 'backend'
    if (!$Python -and !(Test-Path -LiteralPath '.venv\Scripts\python.exe') -and (Test-Path -LiteralPath '.git' -PathType Leaf)) {
        $common = git rev-parse --path-format=absolute --git-common-dir
        if ($common) {
            $shared = Join-Path (Split-Path -Parent $common) '.venv\Scripts\python.exe'
            if (Test-Path -LiteralPath $shared) { $Python = $shared }
        }
    }
    if ($Python) {
        & $Python -m app.messenger
    } elseif (Test-Path -LiteralPath '.venv\Scripts\python.exe') {
        & .\.venv\Scripts\python.exe -m app.messenger
    } else {
        uv run --frozen python -m app.messenger
    }
    if ($LASTEXITCODE -ne 0) { throw 'Messenger exited with an error.' }
} finally {
    $env:MESSENGER_SERVER = $oldServer
    $env:PYTHONPATH = $oldPythonPath
    Pop-Location
}
