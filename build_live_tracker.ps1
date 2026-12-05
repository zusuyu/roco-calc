$ErrorActionPreference = "Stop"
if (-not $IsWindows -and $env:OS -ne "Windows_NT") { throw "Build this executable on Windows." }
Set-Location $PSScriptRoot
python -m pip install -r requirements-live-build.txt
if ($LASTEXITCODE -ne 0) { throw "Dependency installation failed" }
python download_ocr.py
if ($LASTEXITCODE -ne 0) { throw "Failed to download PP-OCRv4 models" }
$captureManifest = Join-Path $PSScriptRoot "packaging/capture.manifest"
python -m PyInstaller --noconfirm --clean --onedir --windowed `
  --collect-submodules mss `
  --collect-all rapidocr `
  --add-data "models/ocr;models/ocr" `
  --add-data "configs/stream_1920x1080.json;configs" `
  --add-data "data/pets.csv;data" `
  --add-data "data/skills.csv;data" `
  --add-data "data/learnsets.csv;data" `
  --add-data "data/natures.csv;data" `
  --add-data "data/type_relations.csv;data" `
  --add-data "data/type_multipliers.csv;data" `
  --name RocoLiveTracker `
  --manifest $captureManifest `
  --distpath dist/live_tracker `
  --workpath build/live_tracker `
  --specpath build `
  windows_live_tracker.py
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }
Write-Host "Built: dist/live_tracker/RocoLiveTracker/RocoLiveTracker.exe"
