Write-Host "========================================"
Write-Host "  Playwright Workspace Connection Setup"
Write-Host "========================================"

# ── Check if already configured ───────────────────────────────────────────────

$azdEnv = @{}
$envLines = @(azd env get-values)
if ($LASTEXITCODE -ne 0) { throw "Failed to read the azd environment." }
foreach ($line in $envLines) {
    if ($line -match '^([^=]+)="(.*)"$') {
        $azdEnv[$Matches[1]] = $Matches[2]
    }
}
$connectionConfigured = $azdEnv['PLAYWRIGHT_CONNECTION_CONFIGURED'] -eq "true"
$existingToolbox = $azdEnv['TOOLBOX_NAME']

if ($connectionConfigured -and $existingToolbox) {
    Write-Host "Playwright connection already configured (toolbox: $existingToolbox)"
    exit 0
}

$scriptDir = Split-Path -Parent $PSCommandPath

# ── Step 1: Setup Playwright connection (skip if already done) ────────────────

if (-not $connectionConfigured) {
    & "$scriptDir\setup-playwright.ps1"
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
} else {
    Write-Host "Playwright connection exists. Skipping connection setup..."
}

# ── Step 2: Setup Toolbox ─────────────────────────────────────────────────────

& "$scriptDir\setup-toolbox.ps1"
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }