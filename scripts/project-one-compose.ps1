param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("up", "down")]
    [string]$Action
)

$ErrorActionPreference = "Stop"

$repositoryRoot = Split-Path -Parent $PSScriptRoot
$projectGroupDirectory = Split-Path -Parent (Split-Path -Parent $repositoryRoot)
$composeFiles = @(
    Get-ChildItem -LiteralPath $projectGroupDirectory -Directory | ForEach-Object {
        $composePath = Join-Path $_.FullName "docker-compose.yml"
        if (Test-Path -LiteralPath $composePath -PathType Leaf) {
            $composeContent = Get-Content -LiteralPath $composePath -Raw
            if ($composeContent -match "(?m)^name:\s*enterprise-ops-platform\s*$") {
                $composePath
            }
        }
    }
)

if ($composeFiles.Count -ne 1) {
    throw "Expected exactly one sibling docker-compose.yml declaring name: enterprise-ops-platform; found $($composeFiles.Count)."
}

if ($Action -eq "up") {
    & docker compose -f $composeFiles[0] up -d
} else {
    & docker compose -f $composeFiles[0] down
}

if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}
