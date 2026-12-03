<#
.SYNOPSIS
将项目的 data 文件夹打包为 ZIP。
.PARAMETER OutputDirectory
输出目录，默认项目根目录。
.EXAMPLE
powershell -File bin/package.ps1
#>
[CmdletBinding()]
param(
    [ValidateNotNullOrEmpty()]
    [string]$OutputDirectory
)

$ErrorActionPreference = 'Stop'
$data = Get-Item -LiteralPath (Join-Path $PSScriptRoot '..\data')
if (!$data.PSIsContainer) {
    throw "项目的 data 路径不是文件夹：$($data.FullName)"
}

if (!$PSBoundParameters.ContainsKey('OutputDirectory')) {
    $OutputDirectory = Join-Path $PSScriptRoot '..'
}
$output = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputDirectory)
$outputPrefix = $output.TrimEnd('\', '/') + '\'
$dataPrefix = $data.FullName.TrimEnd('\', '/') + '\'
if ($outputPrefix.StartsWith($dataPrefix, [StringComparison]::OrdinalIgnoreCase)) {
    throw '输出目录必须位于 data 文件夹之外。'
}

Add-Type -AssemblyName System.IO.Compression.FileSystem
[IO.Directory]::CreateDirectory($output) | Out-Null
$destination = Join-Path $output ('data-' + (Get-Date -Format 'yyyyMMdd-HH：mm') + '.zip')
$temporary = Join-Path $output ('.package-' + [Guid]::NewGuid().ToString('N') + '.tmp')
try {
    [IO.Compression.ZipFile]::CreateFromDirectory(
        $data.FullName,
        $temporary,
        [IO.Compression.CompressionLevel]::Optimal,
        $true,
        [Text.Encoding]::UTF8
    )
    [IO.File]::Move($temporary, $destination)
} finally {
    if ([IO.File]::Exists($temporary)) {
        [IO.File]::Delete($temporary)
    }
}

Write-Output $destination
