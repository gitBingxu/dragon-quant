# Thin compatibility wrapper: canonical installer lives in dragon_quant/sim_trade/.
$ErrorActionPreference = 'Stop'
$canonical = Join-Path $PSScriptRoot '..\dragon_quant\sim_trade\setup_jimeng_sidecar_windows.ps1'
if (-not (Test-Path -LiteralPath $canonical)) {
    Write-Host "[ERROR] Missing canonical installer: $canonical"
    exit 1
}
& $canonical @args
exit $LASTEXITCODE
