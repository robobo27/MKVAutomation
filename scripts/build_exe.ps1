$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$VenvPy = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$PyInstaller = Join-Path $RepoRoot ".venv\Scripts\pyinstaller.exe"

if (-not (Test-Path $PyInstaller)) {
    throw "PyInstaller not found at $PyInstaller. Install dev dependencies first."
}

# Stop running MKVAutomation.exe if it locks dist\MKVAutomation
Stop-ScheduledTask -TaskName "MKVAutomation" -ErrorAction SilentlyContinue
Get-Process -Name "MKVAutomation" -ErrorAction SilentlyContinue | Stop-Process -Force
Start-Sleep -Seconds 1

$DistStageRoot = Join-Path $RepoRoot "build\dist_stage"
$StageDir = Join-Path $DistStageRoot "MKVAutomation"
$TargetDir = Join-Path $RepoRoot "dist\MKVAutomation"

Push-Location $RepoRoot
try {
    & $VenvPy (Join-Path $PSScriptRoot "make_icon.py")
    if ($LASTEXITCODE -ne 0) { throw "Failed to generate icon." }

    if (Test-Path $DistStageRoot) {
        Remove-Item $DistStageRoot -Recurse -Force
    }

    & $PyInstaller `
        --onedir `
        --windowed `
        --noconfirm `
        --clean `
        --distpath $DistStageRoot `
        --name MKVAutomation `
        --icon "assets/mkvautomation.ico" `
        --paths src `
        --add-data "src/mkvautomation/static;mkvautomation/static" `
        --add-data "profiles;profiles" `
        --hidden-import uvicorn.logging `
        --hidden-import uvicorn.loops `
        --hidden-import uvicorn.loops.auto `
        --hidden-import uvicorn.protocols `
        --hidden-import uvicorn.protocols.http `
        --hidden-import uvicorn.protocols.http.auto `
        --hidden-import uvicorn.protocols.websockets `
        --hidden-import uvicorn.protocols.websockets.auto `
        --hidden-import uvicorn.lifespan `
        --hidden-import uvicorn.lifespan.on `
        --hidden-import pystray._win32 `
        --hidden-import mkvautomation.app `
        --hidden-import mkvautomation.bluray `
        --hidden-import mkvautomation.tray `
        run.py

    if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed." }

    New-Item -ItemType Directory -Path $TargetDir -Force | Out-Null
    & robocopy $StageDir $TargetDir /MIR /R:2 /W:1 /NFL /NDL /NJH /NJS /NC /NS
    if ($LASTEXITCODE -ge 8) {
        throw "robocopy sync to $TargetDir failed with exit code $LASTEXITCODE"
    }
    Remove-Item $DistStageRoot -Recurse -Force -ErrorAction SilentlyContinue
} finally {
    Pop-Location
}

$OutExe = Join-Path $RepoRoot "dist\MKVAutomation\MKVAutomation.exe"
if (-not (Test-Path $OutExe)) {
    throw "Expected executable not found at $OutExe"
}
Write-Host "Built standalone executable: $OutExe" -ForegroundColor Green
