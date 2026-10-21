# Regression for interactive Set-Location differing from .NET's working directory.
# Stub WSL at the first prepare call: no compiler, model or experiment is run.
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$originalDirectory = [Environment]::CurrentDirectory
$global:odaPathTestPrepareArguments = $null

function wsl {
    if ($args -contains 'wslpath') {
        $global:LASTEXITCODE = 0
        $path = [string]$args[-1]
        if ($path -notmatch '^([A-Za-z]):/(.*)$') { throw "Not an absolute Windows path: $path" }
        return '/mnt/' + $Matches[1].ToLowerInvariant() + '/' + $Matches[2]
    }
    $global:odaPathTestPrepareArguments = @($args)
    throw 'PATH_TEST_STOP'
}

Push-Location $root
try {
    [Environment]::CurrentDirectory = $env:USERPROFILE
    if ([Environment]::CurrentDirectory -eq (Get-Location).Path) { throw 'Test needs different directories' }
    $linuxRoot = '/mnt/' + $root.Substring(0,1).ToLowerInvariant() + $root.Substring(2).Replace('\','/')
    foreach ($automatic in @($false, $true)) {
        $config = if ($automatic) { '.\examples\libgit2_unescape\auto-experiment.json' } else { '.\examples\libgit2_unescape\experiment.json' }
        $output = '.\evidence\path-test-' + [Guid]::NewGuid().ToString('N')
        $global:odaPathTestPrepareArguments = $null
        try {
            & (Join-Path $root 'run_commit.ps1') -Config $config -Output $output -Repo .
            throw 'Expected to stop before actual preparation'
        } catch {
            if ($_.Exception.Message -ne 'PATH_TEST_STOP') { throw }
        }
        $arguments = $global:odaPathTestPrepareArguments
        $configValue = $arguments[([Array]::IndexOf($arguments, '--config') + 1)]
        $outputValue = $arguments[([Array]::IndexOf($arguments, '--output') + 1)]
        $repoValue = $arguments[([Array]::IndexOf($arguments, '--repo') + 1)]
        if ($configValue -ne ($linuxRoot + '/' + $config.Substring(2).Replace('\','/'))) { throw "Wrong config: $configValue" }
        $expectedOutput = $linuxRoot + '/' + $output.Substring(2).Replace('\','/')
        if ($automatic) { $expectedOutput += '.harness' }
        if ($outputValue -ne $expectedOutput) { throw "Wrong output: $outputValue" }
        if ($repoValue.TrimEnd('/') -ne $linuxRoot.TrimEnd('/')) { throw "Wrong repository: $repoValue" }
    }
    Write-Output 'Passed: interactive relative config/output/repository paths, manual and automatic entrypoints.'
} finally {
    [Environment]::CurrentDirectory = $originalDirectory
    Remove-Variable -Name odaPathTestPrepareArguments -Scope Global
    Pop-Location
}
