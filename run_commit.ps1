param(
    [Parameter(Mandatory=$true)][string]$Config,
    [Parameter(Mandatory=$true)][string]$Output,
    [string]$Repo,
    [string]$Commit,
    [string]$Target,
    [switch]$AutoHarness,
    [string]$Distribution = 'Ubuntu-22.04',
    [string]$LinuxUser = 'root',
    [string]$PythonExecutable = 'python'
)
$ErrorActionPreference = 'Stop'

function LinuxPath([string]$Path) {
    $absolute = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Path).Replace('\','/')
    $mapped = & wsl -d $Distribution -u $LinuxUser -- wslpath -a $absolute
    if ($LASTEXITCODE -ne 0) { throw "wslpath failed: $Path" }
    return ($mapped | Select-Object -Last 1).Trim()
}

# Resolve relative arguments against PowerShell's location, which can differ
# from the process working directory after an interactive Set-Location.
$Config = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Config)
$Output = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Output)

$tool = LinuxPath (Join-Path $PSScriptRoot 'oda_commit.py')
$manifest = LinuxPath $Config
$destination = LinuxPath $Output
$extra = @()
if ($Repo) {
    if (Test-Path -LiteralPath $Repo) { $Repo = LinuxPath $Repo }
    $extra += @('--repo', $Repo)
}
if ($Commit) { $extra += @('--commit', $Commit) }
if ($Target) { $extra += @('--target', $Target) }

$manifestData = Get-Content -LiteralPath $Config -Raw -Encoding UTF8 | ConvertFrom-Json
$needsHarness = $AutoHarness -or [string]::IsNullOrEmpty([string]$manifestData.harness) -or $manifestData.harness -eq 'auto'
if ($needsHarness) {
    if (Test-Path -LiteralPath $Output) { throw 'Use a new output directory' }
    $harnessOutput = $Output + '.harness'
    $harnessLinux = LinuxPath $harnessOutput
    $harnessTool = LinuxPath (Join-Path $PSScriptRoot 'harness_auto.py')
    & wsl -d $Distribution -u $LinuxUser -- python3 $harnessTool prepare --config $manifest --output $harnessLinux @extra
    if ($LASTEXITCODE -ne 0) { throw 'Harness context collection failed; inspect the .harness sibling directory' }
    while ($true) {
        & $PythonExecutable (Join-Path $PSScriptRoot 'harness_auto.py') generate --output $harnessOutput
        if ($LASTEXITCODE -ne 0) { throw 'Harness model request failed; inspect .harness/failure.json' }
        & wsl -d $Distribution -u $LinuxUser -- python3 $harnessTool validate --output $harnessLinux
        if ($LASTEXITCODE -eq 0) { break }
        if ($LASTEXITCODE -ne 2) { throw 'Harness validation failed or exhausted its budget/attempts; no experiment was started' }
    }
    $manifest = $harnessLinux + '/generated-experiment.json'
    # Overrides have already been resolved and pinned by harness preparation.
    $extra = @()
}

& wsl -d $Distribution -u $LinuxUser -- python3 $tool prepare --config $manifest --output $destination @extra
if ($LASTEXITCODE -ne 0) { throw 'prepare failed; inspect failure.json and logs/' }
& $PythonExecutable (Join-Path $PSScriptRoot 'oda_commit.py') summarize --output $Output
if ($LASTEXITCODE -ne 0) { throw 'summarize failed; model configuration may be missing' }
& wsl -d $Distribution -u $LinuxUser -- python3 $tool finish --output $destination
if ($LASTEXITCODE -ne 0) { throw 'finish incomplete; inspect summary.json/failure.json' }
