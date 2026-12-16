# Build the Windows app folder and the per-user installer D365DataTools-Setup.exe.
#
#   pwsh packaging/build_windows.ps1
#
# Outputs: dist\D365DataTools\ (D365DataTools.exe + d365.exe) and dist\D365DataTools-Setup.exe
#
# Environment (all optional):
#   D365_BUILD_DIR / D365_DIST_DIR   work and output folders (default: build / dist)
#   D365_SKIP_SYNC=1                 use the current uv environment instead of a fresh one
#   ISCC                             path to Inno Setup's ISCC.exe (default: found on PATH or
#                                    in Program Files)
#   WINDOWS_SIGN_CMD                 a signing command; "{file}" is replaced with each file to
#                                    sign, e.g. 'signtool sign /fd sha256 /a /tr http://timestamp.digicert.com /td sha256 "{file}"'
$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$Root = Resolve-Path (Join-Path $PSScriptRoot "..")
Set-Location $Root

$BuildDir = if ($env:D365_BUILD_DIR) { $env:D365_BUILD_DIR } else { "build" }
$DistDir = if ($env:D365_DIST_DIR) { $env:D365_DIST_DIR } else { "dist" }

function Invoke-Checked {
    param([string]$Exe, [string[]]$Arguments)
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Exe $($Arguments -join ' ') failed with exit code $LASTEXITCODE" }
}

function Invoke-Sign {
    param([string]$File)
    if (-not $env:WINDOWS_SIGN_CMD) { return }
    $cmd = $env:WINDOWS_SIGN_CMD.Replace("{file}", $File)
    Write-Host "Signing $File"
    cmd.exe /c $cmd
    if ($LASTEXITCODE -ne 0) { throw "signing failed for $File" }
}

if ($env:D365_SKIP_SYNC -ne "1") {
    # A separate environment keeps optional extras (pyarrow, pyodbc) out of the bundle.
    $env:UV_PROJECT_ENVIRONMENT = Join-Path $Root "$BuildDir\venv-desktop"
    Invoke-Checked uv @("sync", "--frozen", "--no-dev", "--extra", "desktop", "--group", "build")
}

$Version = (& uv run --no-sync python -c "import d365tool; print(d365tool.__version__)").Trim()
Write-Host "Building D365 Data Tools $Version"

if (-not (Test-Path "packaging\icons\d365.ico")) {
    Invoke-Checked uv @("run", "--no-sync", "python", "packaging\make_icons.py")
}

# The C# / VB.NET script host ships inside the app (same output as build_csharp_host.sh).
if ($env:D365_SKIP_CSHARP_HOST -ne "1") {
    $HostOut = Join-Path $Root "src\d365tool\hosts\csharp_host"
    $Dotnet = (Get-Command dotnet -ErrorAction SilentlyContinue)
    if ($Dotnet) {
        if (Test-Path $HostOut) { Remove-Item -Recurse -Force $HostOut }
        Invoke-Checked $Dotnet.Source @(
            "publish", "hosts\csharp\D365ScriptHost.csproj", "-c", "Release", "-o", $HostOut,
            "-p:UseAppHost=false", "-nologo", "-v", "quiet"
        )
        Get-ChildItem $HostOut -Filter *.pdb | Remove-Item -Force
    } else {
        Write-Warning "C# script host not built (no .NET SDK on PATH)"
    }
}

Invoke-Checked uv @(
    "run", "--no-sync", "pyinstaller", "--noconfirm", "--clean",
    "--distpath", $DistDir, "--workpath", "$BuildDir\pyinstaller", "packaging\d365.spec"
)

$AppDir = Join-Path $DistDir "D365DataTools"
Invoke-Sign (Join-Path $AppDir "D365DataTools.exe")
Invoke-Sign (Join-Path $AppDir "d365.exe")

Write-Host "Checking the frozen app"
$SmokeHome = Join-Path ([System.IO.Path]::GetTempPath()) ("d365-smoke-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $SmokeHome | Out-Null
$env:D365TOOL_HOME = $SmokeHome
try {
    Invoke-Checked (Join-Path $AppDir "d365.exe") @("version")
    Invoke-Checked (Join-Path $AppDir "d365.exe") @("--help") | Out-Null
    # The windowed exe has no console; run its smoke test and check the exit code.
    $p = Start-Process -FilePath (Join-Path $AppDir "D365DataTools.exe") -ArgumentList "--smoke-test" -Wait -PassThru -NoNewWindow
    if ($p.ExitCode -ne 0) { throw "smoke test failed with exit code $($p.ExitCode)" }
}
finally {
    Remove-Item Env:\D365TOOL_HOME
    Remove-Item -Recurse -Force $SmokeHome -ErrorAction SilentlyContinue
}

$Iscc = $env:ISCC
if (-not $Iscc) {
    $found = Get-Command iscc.exe -ErrorAction SilentlyContinue
    if ($found) { $Iscc = $found.Source }
}
if (-not $Iscc) {
    foreach ($p in @("${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe", "$env:ProgramFiles\Inno Setup 6\ISCC.exe")) {
        if (Test-Path $p) { $Iscc = $p; break }
    }
}
if (-not $Iscc) { throw "Inno Setup 6 (ISCC.exe) not found; install it or set ISCC." }

$AppDirFull = (Resolve-Path $AppDir).Path
$DistFull = (Resolve-Path $DistDir).Path
Invoke-Checked $Iscc @(
    "/Qp",
    "/DAppVersion=$Version",
    "/DSourceDir=$AppDirFull",
    "/DOutputDir=$DistFull",
    "packaging\windows\installer.iss"
)
$Setup = Join-Path $DistDir "D365DataTools-Setup.exe"
Invoke-Sign $Setup

$appSize = (Get-ChildItem -Recurse $AppDir | Measure-Object -Property Length -Sum).Sum / 1MB
$setupSize = (Get-Item $Setup).Length / 1MB
Write-Host ("App folder: {0} ({1:N0} MB)" -f $AppDir, $appSize)
Write-Host ("Installer:  {0} ({1:N0} MB)" -f $Setup, $setupSize)
