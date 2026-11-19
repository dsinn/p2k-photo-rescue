# Builds release\P2K-Photo-Rescue-<version>.zip: the .exe, Zadig, the user guide and the source.
# Run from this folder:  powershell -ExecutionPolicy Bypass -File build.ps1 [-Version 1.2.0]
# Without -Version, the version comes from `git describe`, or is "dev" outside git.
# See docs/releasing.md.
param([string]$Version)
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

if (-not $Version) {
    $Version = 'dev'
    if (Get-Command git -ErrorAction SilentlyContinue) {
        # PowerShell 5.1 turns a native command's stderr into an error under 'Stop'
        $ErrorActionPreference = 'Continue'
        $d = git describe --tags --always --dirty 2>$null
        $ok = $LASTEXITCODE -eq 0
        $ErrorActionPreference = 'Stop'
        if ($ok -and $d) { $Version = "$d" -replace '^v', '' }
    }
}
if ($Version -notmatch '^[0-9A-Za-z][0-9A-Za-z._+-]*$') { throw "bad version: $Version" }
Write-Host "Building version $Version"

# Zadig is downloaded from its official release and checked against a known hash.
$zadigUrl  = 'https://github.com/pbatard/libwdi/releases/download/v1.5.1/zadig-2.9.exe'
$zadigHash = '4ECAA95DF3DA3621486A043AEF8B3050B8BAFE7C901402871E816229EF82039B'
$zadig     = 'vendor\zadig-2.9.exe'

if (-not (Test-Path .venv)) { python -m venv .venv }
.venv\Scripts\python -m pip install -q --disable-pip-version-check `
    pyusb==1.3.1 libusb-package==1.0.30.1 pyserial==3.5 pyinstaller==6.22.3
if ($LASTEXITCODE -ne 0) { throw 'pip install failed' }

.venv\Scripts\python -m unittest -q test_p2k_rescue
if ($LASTEXITCODE -ne 0) { throw 'tests failed' }

if (-not (Test-Path $zadig)) {
    New-Item -ItemType Directory -Force vendor | Out-Null
    Invoke-WebRequest -UseBasicParsing $zadigUrl -OutFile $zadig
}
if ((Get-FileHash $zadig -Algorithm SHA256).Hash -ne $zadigHash) {
    Remove-Item $zadig
    throw 'zadig-2.9.exe does not match the expected SHA-256; refusing to package it'
}

# The .exe reports this version on screen and in its log.
[IO.File]::WriteAllText((Join-Path $PWD '_version.py'), "VERSION = `"$Version`"`n")

.venv\Scripts\pyinstaller --noconfirm --clean --onefile --console `
    --name P2K-Photo-Rescue `
    --collect-binaries libusb_package --collect-data libusb_package `
    --hidden-import usb.backend.libusb1 --hidden-import _version `
    --workpath build --distpath dist --specpath build `
    p2k_rescue.py
if ($LASTEXITCODE -ne 0) { throw 'pyinstaller failed' }

$stage = 'release\P2K Photo Rescue'
if (Test-Path release) { Remove-Item -Recurse -Force release }
New-Item -ItemType Directory -Force "$stage\source" | Out-Null
Copy-Item dist\P2K-Photo-Rescue.exe, $zadig $stage
Copy-Item p2k_rescue.py, test_p2k_rescue.py, build.ps1, LICENSE, README.md, .gitignore "$stage\source"
Copy-Item -Recurse docs "$stage\source\docs"

# READ ME FIRST.txt = the "Using it" section of README.md, as plain text
$md = Get-Content README.md -Raw -Encoding UTF8
$m = [regex]::Match($md, '(?s)<!-- user-guide:start -->\s*(.*?)\s*<!-- user-guide:end -->')
if (-not $m.Success) { throw 'README.md is missing the user-guide markers' }
$guide = $m.Groups[1].Value -replace '`', ''
$text = "P2K PHOTO RESCUE $Version`r`nCopies the photos and all other files off an old Motorola RAZR.`r`n" +
        "It only reads from the phone; nothing on it is changed or deleted.`r`n`r`n" +
        ($guide -replace "`r?`n", "`r`n") + "`r`n`r`nFree software (GPL-2.0-or-later); source code in `"source`".`r`n"
[IO.File]::WriteAllText((Join-Path $PWD "$stage\READ ME FIRST.txt"), $text)

# Windows' own bsdtar writes a standard zip (Compress-Archive in PowerShell 5.1
# writes backslashes in entry names, which breaks unzipping on Mac/Linux).
$zip = "release\P2K-Photo-Rescue-$Version.zip"
& "$env:SystemRoot\System32\tar.exe" -a -cf $zip -C release 'P2K Photo Rescue'
if ($LASTEXITCODE -ne 0) { throw 'zip failed' }
Get-ChildItem -Recurse release | Select-Object FullName, Length
