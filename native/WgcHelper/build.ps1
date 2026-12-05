[CmdletBinding()]
param(
    [ValidateSet('Debug', 'Release')]
    [string]$Configuration = 'Release'
)

$ErrorActionPreference = 'Stop'

if ($env:OS -ne 'Windows_NT') {
    throw 'This helper must be built on Windows. Run this script from Windows PowerShell or PowerShell 7 on Windows.'
}

$projectPath = Join-Path $PSScriptRoot 'WgcHelper.csproj'
$repositoryRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
$targetFramework = 'net8.0-windows10.0.18362.0'

$sdkVersion = (& dotnet --version)
if ($LASTEXITCODE -ne 0) {
    throw 'Could not run dotnet. Install the .NET 8 SDK and try again.'
}
$sdkVersion = $sdkVersion.Trim()
if (-not $sdkVersion.StartsWith('8.')) {
    throw "The WGC helper requires the .NET 8 SDK; found '$sdkVersion'."
}

Push-Location $repositoryRoot
try {
    & dotnet restore $projectPath
    if ($LASTEXITCODE -ne 0) {
        throw 'NuGet restore failed.'
    }

    & dotnet build $projectPath --configuration $Configuration --no-restore `
        -p:ContinuousIntegrationBuild=true -p:Deterministic=true
    if ($LASTEXITCODE -ne 0) {
        throw 'WGC helper build failed.'
    }
}
finally {
    Pop-Location
}

$outputDirectory = Join-Path $PSScriptRoot (Join-Path 'bin' (Join-Path $Configuration $targetFramework))
$requiredFiles = @(
    'WgcHelper.exe',
    'WgcHelper.dll',
    'WgcHelper.deps.json',
    'WgcHelper.runtimeconfig.json'
)
foreach ($file in $requiredFiles) {
    $path = Join-Path $outputDirectory $file
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
        throw "Build finished without the expected output '$path'."
    }
}

Write-Host "WGC helper built successfully: $outputDirectory"
