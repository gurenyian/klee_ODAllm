param(
    [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$')]
    [string]$RunName = ('int64-' + (Get-Date -Format 'yyyyMMdd-HHmmss')),
    [switch]$FreshLlm,
    [string]$Distribution = 'Ubuntu-22.04',
    [string]$LinuxUser = 'root',
    [string]$PythonExecutable = 'python'
)
$ErrorActionPreference = 'Stop'
Push-Location $PSScriptRoot
try {
    $reproScriptPath = (Join-Path $PSScriptRoot 'reproduce_int64.py').Replace('\','/')
    $reproLinuxScript = (& wsl -d $Distribution -u $LinuxUser -- wslpath -u -a $reproScriptPath)
    if ($LASTEXITCODE -ne 0) { throw 'Could not map the checkout path into WSL' }
    $reproLinuxScript = ($reproLinuxScript | Select-Object -Last 1).Trim()
    Write-Host "Run: $RunName"
    Write-Host ('LLM: ' + $(if ($FreshLlm) { 'fresh requests' } else { 'saved LLM output, zero new requests' }))
    $reproInitArgs = @('reproduce_int64.py', 'init', '--run', $RunName)
    if ($FreshLlm) { $reproInitArgs += '--fresh-llm' }
    & $PythonExecutable @reproInitArgs
    if ($LASTEXITCODE -ne 0) { throw 'init failed' }
    foreach ($reproStage in @('build', 'prepare', 'generate', 'refine', 'validate', 'evaluate', 'report')) {
        Write-Host "--- $reproStage ---"
        if ($reproStage -in @('build', 'prepare', 'validate', 'evaluate')) {
            & wsl -d $Distribution -u $LinuxUser -- python3 $reproLinuxScript $reproStage --run $RunName
        } else {
            & $PythonExecutable reproduce_int64.py $reproStage --run $RunName
        }
        if ($LASTEXITCODE -ne 0) { throw "$reproStage failed; inspect evidence/int64-repro/$RunName" }
    }
    Write-Host "Done: $PSScriptRoot\evidence\int64-repro\$RunName\summary.json"
} finally {
    Pop-Location
}
