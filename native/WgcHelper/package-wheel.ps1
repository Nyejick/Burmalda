[CmdletBinding()]
param(
    [ValidateSet('Release')]
    [string]$Configuration = 'Release'
)

$ErrorActionPreference = 'Stop'

if ($env:OS -ne 'Windows_NT') {
    throw 'The packaged WGC wheel must be built on Windows.'
}

$repositoryRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
$targetFramework = 'net8.0-windows10.0.18362.0'
$helperOutput = Join-Path $PSScriptRoot (Join-Path 'bin' (Join-Path $Configuration $targetFramework))
$packageStaging = Join-Path $repositoryRoot 'screenshot_mcp_server\_native\WgcHelper'
$artifactRoot = Join-Path $repositoryRoot 'artifacts\wgc-helper'
$wheelDirectory = Join-Path $artifactRoot 'wheel'
$rawOutputDirectory = Join-Path $artifactRoot 'dotnet-output'

if (-not (Test-Path -LiteralPath (Join-Path $helperOutput 'WgcHelper.exe') -PathType Leaf)) {
    throw "The expected build output was not found: $helperOutput"
}
if (Test-Path -LiteralPath $packageStaging) {
    throw "Refusing to overwrite existing package staging files: $packageStaging"
}

New-Item -ItemType Directory -Path $packageStaging -Force | Out-Null
New-Item -ItemType Directory -Path $wheelDirectory -Force | Out-Null
New-Item -ItemType Directory -Path $rawOutputDirectory -Force | Out-Null

try {
    Copy-Item -Path (Join-Path $helperOutput '*') -Destination $packageStaging -Recurse -Force
    Copy-Item -Path (Join-Path $helperOutput '*') -Destination $rawOutputDirectory -Recurse -Force

    & python -m pip wheel $repositoryRoot --no-deps --wheel-dir $wheelDirectory `
        --config-settings=--build-option=--plat-name=win_amd64
    if ($LASTEXITCODE -ne 0) {
        throw 'Python wheel build failed.'
    }

    $wheels = @(Get-ChildItem -LiteralPath $wheelDirectory -Filter '*.whl' -File)
    if ($wheels.Count -ne 1) {
        throw "Expected exactly one wheel in '$wheelDirectory', found $($wheels.Count)."
    }

    & python (Join-Path $repositoryRoot 'scripts\verify_wgc_wheel.py') --wheel $wheels[0].FullName
    if ($LASTEXITCODE -ne 0) {
        throw 'The wheel is missing one or more required WGC helper files.'
    }
}
finally {
    Remove-Item -LiteralPath $packageStaging -Recurse -Force -ErrorAction SilentlyContinue
}

Write-Host "WGC helper wheel and raw .NET output are ready under $artifactRoot"
