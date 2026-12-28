# Build the two Cardputer images locally. This command never opens a serial port.
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'
$pio = Join-Path $root '.venv\Scripts\pio.exe'
if (-not (Test-Path -LiteralPath $python)) {
    throw 'Create the project virtual environment first (see README.md).'
}
if (-not (Test-Path -LiteralPath $pio)) {
    & $python -m pip install platformio
    if ($LASTEXITCODE -ne 0) { throw 'PlatformIO installation failed' }
}
& $pio run -d (Join-Path $root 'firmware') -j 4
if ($LASTEXITCODE -ne 0) { throw 'Cardputer firmware build failed' }
& $python (Join-Path $root 'tools\make_release.py')
if ($LASTEXITCODE -ne 0) { throw 'Firmware packaging failed' }
