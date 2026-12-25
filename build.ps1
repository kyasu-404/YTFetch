param([switch]$SkipInstall, [string]$OutputDir = "dist")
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
Invoke-Checked $python @("-m","PyInstaller","--onefile","--windowed","--manifest","src/app.manifest","--noconfirm","--noupx","--collect-data","sv_ttk","--distpath",$OutputDir,"--name","YTFetch","--icon","src/app.ico","--add-data","src/app.ico:.","--add-data","src/logo.png:.","--add-data","notices:notices","--add-data","LICENSE:.","src/main.py")
$exe = (Resolve-Path -LiteralPath (Join-Path $OutputDir "YTFetch.exe")).Path
$test = Start-Process -FilePath $exe -ArgumentList '--smoke-test' -Wait -PassThru -WindowStyle Hidden
if ($test.ExitCode -ne 0) { throw 'EXE smoke test failed' }
$hash = (Get-FileHash $exe -Algorithm SHA256).Hash.ToLowerInvariant()
[System.IO.File]::WriteAllText("$exe.sha256", "$hash  YTFetch.exe`n", [System.Text.Encoding]::ASCII)
Write-Output "$exe  SHA256 $hash"
