# Start Tropos from any working directory using the locked local runtime.
param(
    [ValidateRange(1, 65535)]
    [int]$Port = 8000,
    [string]$DataDirectory = ""
)
$ErrorActionPreference = "Stop"
$Repo = Split-Path -Parent $PSScriptRoot
$Api = Join-Path $Repo "apps/api"
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    throw "uv is required. Install uv and run this script again."
}
if (-not $DataDirectory) {
    $DataDirectory = Join-Path $Api ".tropos"
} else {
    $DataDirectory = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($DataDirectory)
}

$uvArgs = @("run", "--locked", "--no-dev", "--no-editable")
$EnvFile = Join-Path $Repo ".env"
if (Test-Path -LiteralPath $EnvFile -PathType Leaf) {
    $uvArgs += @("--env-file", $EnvFile)
}
$uvArgs += @("tropos", "web", "--host", "127.0.0.1", "--port", "$Port",
    "--database", (Join-Path $DataDirectory "tropos.db"),
    "--trace-file", (Join-Path $DataDirectory "traces.jsonl"))

Push-Location $Api
try {
    & uv @uvArgs
    $ExitCode = $LASTEXITCODE
} finally {
    Pop-Location
}
exit $ExitCode
