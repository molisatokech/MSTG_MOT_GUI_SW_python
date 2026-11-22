[CmdletBinding()]
param(
    [string]$PythonExe = "python"
)

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$MainScript = Join-Path $ProjectRoot "main.py"
$IconFile = Join-Path $ProjectRoot "HL.ico"

if (-not (Test-Path -LiteralPath $MainScript)) {
    throw "main.py not found: $MainScript"
}

if (-not (Test-Path -LiteralPath $IconFile)) {
    throw "HL.ico not found: $IconFile"
}

$Version = (& $PythonExe -c "import app_version; print(app_version.get_display_version())").Trim()
if (-not $Version) {
    throw "Unable to determine app version from app_version.py"
}

$OutputDir = Join-Path $ProjectRoot "dist_nuitka"
$OutputName = "MSTG_Drive_Module_Control_SW_Rev.$Version.exe"

$vendorDlls = @(
    "C:\Windows\System32\PCANBasic.dll",
    "C:\Windows\System32\canlib32.dll"
) | Where-Object { Test-Path -LiteralPath $_ }

$nuitkaArgs = @(
    "-m",
    "nuitka",
    "--standalone",
    "--onefile",
    "--assume-yes-for-downloads",
    "--windows-console-mode=disable",
    "--enable-plugins=pyqt5,data-files,dll-files",
    "--include-qt-plugins=all",
    "--include-package=can.interfaces.pcan",
    "--include-package=can.interfaces.kvaser",
    "--include-package=can.interfaces.slcan",
    "--include-package=can.interfaces.gs_usb",
    "--include-package=serial",
    "--include-package=usb",
    "--include-package=gs_usb",
    "--include-package=canopen",
    "--include-data-dir=$(Join-Path $ProjectRoot 'eds')=eds",
    "--include-module=psutil",
    "--include-package-data=pyqtgraph",
    "--nofollow-import-to=PySide6,PySide2,PyQt6,shiboken6,matplotlib,scipy,PIL",
    "--include-data-files=$IconFile=HL.ico",
    "--windows-icon-from-ico=$IconFile",
    "--output-dir=$OutputDir",
    "--output-filename=$OutputName",
    "--remove-output",
    "--no-pyi-file",
    $MainScript
)

foreach ($dllPath in $vendorDlls) {
    $dllName = Split-Path -Leaf $dllPath
    $nuitkaArgs += "--include-data-files=$dllPath=$dllName"
}

Write-Host "Building with Nuitka..."
Write-Host "Output:" (Join-Path $OutputDir $OutputName)
if ($vendorDlls.Count -gt 0) {
    Write-Host "Bundled vendor DLLs:" ($vendorDlls -join ", ")
}

& $PythonExe @nuitkaArgs

if ($LASTEXITCODE -ne 0) {
    throw "Nuitka build failed with exit code $LASTEXITCODE"
}

Write-Host "Build completed."
