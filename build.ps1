param([switch]$SkipInstall, [string]$OutputDir = "dist")
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

function Invoke-CargoChecked {
    param([string[]]$Arguments)
    & cargo @Arguments
    if ($LASTEXITCODE -ne 0) { throw "cargo $Arguments exited with $LASTEXITCODE" }
}

if (-not [Environment]::Is64BitOperatingSystem -or (rustc -vV) -notcontains 'host: x86_64-pc-windows-msvc') {
    throw 'Install Rust stable x86_64-pc-windows-msvc and Visual Studio C++ Build Tools.'
}
foreach ($tool in 'ffmpeg.exe','ffprobe.exe') {
    if (-not (Get-Command $tool -CommandType Application -ErrorAction SilentlyContinue)) {
        throw "$tool is required on PATH for media tests."
    }
}

$flags = @('--locked')
if ($SkipInstall) { $flags += '--offline' }
Invoke-CargoChecked (@('test') + $flags)
Invoke-CargoChecked (@('build','--release') + $flags)

$targetDir = (cargo metadata --no-deps --format-version 1 --locked | ConvertFrom-Json).target_directory
if ($LASTEXITCODE -ne 0) { throw 'Cannot determine Cargo target directory.' }
$destination = New-Item -ItemType Directory -Force -Path $OutputDir
$exe = Join-Path $destination.FullName 'YTFetch.exe'
$binary = Join-Path $targetDir 'release\YTFetch.exe'
if ($binary -ne $exe) { Copy-Item -LiteralPath $binary -Destination $exe -Force }
$test = Start-Process -FilePath $exe -ArgumentList '--smoke-test' -Wait -PassThru -WindowStyle Hidden
if ($test.ExitCode -ne 0) { throw 'EXE smoke test failed' }
$hash = (Get-FileHash -LiteralPath $exe -Algorithm SHA256).Hash.ToLowerInvariant()
[System.IO.File]::WriteAllText("$exe.sha256", "$hash  YTFetch.exe`n", [System.Text.Encoding]::ASCII)
Write-Output "$exe  SHA256 $hash"
