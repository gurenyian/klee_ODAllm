param(
    [Parameter(Mandatory=$true)][string]$Config,
    [Parameter(Mandatory=$true)][string]$Output,
    [string]$Repo,
    [string]$Commit,
    [string]$Target,
    [string]$Distribution = 'Ubuntu-22.04',
    [string]$LinuxUser = 'root',
    [string]$PythonExecutable = 'python'
)
$ErrorActionPreference = 'Stop'

function LinuxPath([string]$Path) {
    $absolute = [System.IO.Path]::GetFullPath($Path).Replace('\','/')
    $mapped = & wsl -d $Distribution -u $LinuxUser -- wslpath -a $absolute
    if ($LASTEXITCODE -ne 0) { throw "wslpath failed: $Path" }
    return ($mapped | Select-Object -Last 1).Trim()
}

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

& wsl -d $Distribution -u $LinuxUser -- python3 $tool prepare --config $manifest --output $destination @extra
if ($LASTEXITCODE -ne 0) { throw 'prepare failed; inspect failure.json and logs/' }
& $PythonExecutable (Join-Path $PSScriptRoot 'oda_commit.py') summarize --output ([System.IO.Path]::GetFullPath($Output))
if ($LASTEXITCODE -ne 0) { throw 'summarize failed; model configuration may be missing' }
& wsl -d $Distribution -u $LinuxUser -- python3 $tool finish --output $destination
if ($LASTEXITCODE -ne 0) { throw 'finish incomplete; inspect summary.json/failure.json' }
