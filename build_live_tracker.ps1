$ErrorActionPreference = "Stop"
if (-not $IsWindows -and $env:OS -ne "Windows_NT") { throw "Build this executable on Windows." }
Set-Location $PSScriptRoot
# GitHub Actions 英文 Windows 控制台默认 cp1252，强制 Python 使用 UTF-8 输出中文日志
$env:PYTHONUTF8 = "1"
python -m pip install -r requirements-live-build.txt
if ($LASTEXITCODE -ne 0) { throw "Dependency installation failed" }
python download_ocr.py
if ($LASTEXITCODE -ne 0) { throw "Failed to download PP-OCRv4 models" }
$captureManifest = Join-Path $PSScriptRoot "packaging/capture.manifest"
python -m PyInstaller --noconfirm --clean --onedir --windowed `
  --collect-submodules mss `
  --collect-all rapidocr `
  --hidden-import numpy._core._exceptions `
  --add-data "$PSScriptRoot\models\ocr;models/ocr" `
  --add-data "$PSScriptRoot\configs\stream_1920x1080.json;configs" `
  --add-data "$PSScriptRoot\data\pets.csv;data" `
  --add-data "$PSScriptRoot\data\skills.csv;data" `
  --add-data "$PSScriptRoot\data\learnsets.csv;data" `
  --add-data "$PSScriptRoot\data\natures.csv;data" `
  --add-data "$PSScriptRoot\data\type_relations.csv;data" `
  --add-data "$PSScriptRoot\data\type_multipliers.csv;data" `
  --name RocoLiveTracker `
  --manifest $captureManifest `
  --distpath dist/live_tracker `
  --workpath build/live_tracker `
  --specpath build `
  windows_live_tracker.py
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }
Write-Host "Built: dist/live_tracker/RocoLiveTracker/RocoLiveTracker.exe"
