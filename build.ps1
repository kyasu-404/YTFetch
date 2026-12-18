param([switch]$SkipInstall)
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
function Invoke-Checked {
    param([string]$Program, [string[]]$Arguments)
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Program exited with $LASTEXITCODE" }
}
$python = ".\.venv\Scripts\python.exe"
if (!(Test-Path $python)) { Invoke-Checked "python" @("-m","venv",".venv") }
if (!$SkipInstall) { Invoke-Checked $python @("-m","pip","install","-r","requirements.txt") }
Invoke-Checked $python @("-m","unittest","discover","-s","tests","-v")
Invoke-Checked $python @("-m","PyInstaller","--onefile","--windowed","--noconfirm","--noupx","--name","YTFetch","--icon","src/app.ico","--add-data","src/app.ico:.","--add-data","src/logo.png:.","--add-data","notices:notices","--add-data","LICENSE:.","src/main.py")
$exe = (Resolve-Path .\dist\YTFetch.exe).Path
$test = Start-Process -FilePath $exe -ArgumentList '--smoke-test' -Wait -PassThru -WindowStyle Hidden
if ($test.ExitCode -ne 0) { throw 'EXE smoke test failed' }
$hash = (Get-FileHash $exe -Algorithm SHA256).Hash.ToLowerInvariant()
"$hash  YTFetch.exe" | Set-Content -Encoding ascii .\dist\YTFetch.exe.sha256
Write-Output "$exe  SHA256 $hash"
