<#
.SYNOPSIS
    Secure user-space installer for vramfit on Windows (zero unsigned .exe SmartScreen warnings).

.DESCRIPTION
    1. Verifies Python 3.10+ with Tkinter (auto-installs official signed Python 3.12 via winget if missing).
    2. Downloads the official vramfit release source archive + SHA256SUMS.txt over HTTPS (TLS 1.2+).
    3. Strictly verifies the SHA-256 checksum and blocks tar path-traversal before extracting.
    4. Installs vramfit into %LOCALAPPDATA%\vramfit-app and creates:
       - CLI & HUD commands in %LOCALAPPDATA%\vramfit\bin (added to User PATH)
       - Start Menu shortcut "vramfit HUD" launching PSF-signed pythonw.exe directly (no SmartScreen warning)
    5. Checks for Ollama / llama-server and optionally installs official Ollama via winget.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\install_windows.ps1
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\install_windows.ps1 -Version v1.0.1 -InstallOllama
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\install_windows.ps1 -Uninstall
#>
[CmdletBinding()]
param(
    [string]$Version = "latest",
    [switch]$InstallOllama,
    [switch]$NoPrompt,
    [switch]$Uninstall,
    [string]$LocalArchive = ""
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
} catch {
    # PowerShell 7+ enforces modern TLS by default
}

$RepoOwner = "YunusEmreKahraman04"
$RepoName = "VRAMFIT"
$AppDir = Join-Path $env:LOCALAPPDATA "vramfit-app"
$BinDir = Join-Path (Join-Path $env:LOCALAPPDATA "vramfit") "bin"
$StartMenuDir = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"
$ShortcutPath = Join-Path $StartMenuDir "vramfit HUD.lnk"

function Write-Info([string]$Msg) { Write-Host "[INFO] $Msg" -ForegroundColor Cyan }
function Write-Ok([string]$Msg)   { Write-Host "[OK]   $Msg" -ForegroundColor Green }
function Write-Warn([string]$Msg) { Write-Host "[WARN] $Msg" -ForegroundColor Yellow }

function Refresh-SessionPath {
    $machinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    $parts = @()
    if ($machinePath) { $parts += $machinePath }
    if ($userPath)    { $parts += $userPath }
    $env:Path = ($parts -join ";")
}

function Add-ToUserPath([string]$Dir) {
    $current = [Environment]::GetEnvironmentVariable("Path", "User")
    $entries = @()
    if ($current) {
        $entries = $current.Split(";") | Where-Object { $_ -and $_.Trim() -ne "" }
    }
    $normTarget = $Dir.TrimEnd("\").ToLowerInvariant()
    $exists = $false
    foreach ($e in $entries) {
        if ($e.TrimEnd("\").ToLowerInvariant() -eq $normTarget) {
            $exists = $true
            break
        }
    }
    if (-not $exists) {
        $newPath = (($entries + $Dir) -join ";")
        [Environment]::SetEnvironmentVariable("Path", $newPath, "User")
        Refresh-SessionPath
        Write-Ok "Added $Dir to User PATH"
    }
}

function Remove-FromUserPath([string]$Dir) {
    $current = [Environment]::GetEnvironmentVariable("Path", "User")
    if (-not $current) { return }
    $normTarget = $Dir.TrimEnd("\").ToLowerInvariant()
    $kept = $current.Split(";") | Where-Object {
        $_ -and $_.Trim() -ne "" -and ($_.TrimEnd("\").ToLowerInvariant() -ne $normTarget)
    }
    [Environment]::SetEnvironmentVariable("Path", ($kept -join ";"), "User")
    Refresh-SessionPath
}

function Invoke-Uninstall {
    Write-Info "Uninstalling vramfit..."
    if (Test-Path $ShortcutPath) {
        Remove-Item -Force $ShortcutPath
        Write-Ok "Removed Start Menu shortcut: $ShortcutPath"
    }
    if (Test-Path $AppDir) {
        Remove-Item -Recurse -Force $AppDir
        Write-Ok "Removed $AppDir"
    }
    if (Test-Path $BinDir) {
        Remove-Item -Recurse -Force $BinDir
        Write-Ok "Removed $BinDir"
    }
    Remove-FromUserPath $BinDir
    Write-Ok "vramfit uninstalled cleanly."
}

if ($Uninstall) {
    Invoke-Uninstall
    exit 0
}

function Find-ValidPython {
    $candidates = New-Object System.Collections.Generic.List[string]

    # 1. PATH commands (skipping 0-byte WindowsApps Store stubs via runtime validation below)
    foreach ($cmdName in @("python", "python3")) {
        $cmd = Get-Command $cmdName -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source -and (Test-Path $cmd.Source)) {
            $candidates.Add($cmd.Source)
        }
    }

    # 2. Windows Python Launcher (py.exe)
    $pyLauncher = Get-Command "py" -ErrorAction SilentlyContinue
    if ($pyLauncher -and $pyLauncher.Source) {
        try {
            $resolved = & $pyLauncher.Source -3 -c "import sys; print(sys.executable)" 2>$null
            if ($LASTEXITCODE -eq 0 -and $resolved) {
                $candidates.Add(($resolved | Select-Object -First 1).Trim())
            }
        } catch { }
    }

    # 3. Standard user & system install directories
    $searchRoots = @(
        (Join-Path $env:LOCALAPPDATA "Programs\Python"),
        (Join-Path $env:ProgramFiles "Python*")
    )
    foreach ($root in $searchRoots) {
        if (Test-Path $root) {
            Get-ChildItem -Path $root -Directory -ErrorAction SilentlyContinue |
                Sort-Object Name -Descending |
                ForEach-Object {
                    $exe = Join-Path $_.FullName "python.exe"
                    if (Test-Path $exe) { $candidates.Add($exe) }
                }
        }
    }

    $seen = @{}
    foreach ($cand in $candidates) {
        if (-not $cand -or $seen.ContainsKey($cand.ToLowerInvariant())) { continue }
        $seen[$cand.ToLowerInvariant()] = $true
        # Skip Microsoft Store alias stubs explicitly
        if ($cand -like "*\Microsoft\WindowsApps\*") { continue }
        if (-not (Test-Path $cand)) { continue }
        try {
            $out = & $cand -c "import sys, tkinter; assert sys.version_info >= (3, 10); print(sys.executable)" 2>$null
            if ($LASTEXITCODE -eq 0 -and $out) {
                $realPy = ($out | Select-Object -First 1).Trim()
                if ($realPy -and (Test-Path $realPy)) {
                    return $realPy
                }
            }
        } catch { }
    }
    return $null
}

function Ensure-Python {
    $py = Find-ValidPython
    if ($py) {
        $ver = (& $py -c "import sys; print('.'.join(map(str, sys.version_info[:3])))").Trim()
        Write-Ok "Found signed Python $ver (with Tkinter): $py"
        return $py
    }

    Write-Warn "Python 3.10+ (with Tkinter) was not found."
    $winget = Get-Command "winget" -ErrorAction SilentlyContinue
    if (-not $winget) {
        throw "winget is not available. Please install official Python 3.12 from https://www.python.org/downloads/ and re-run this installer."
    }

    Write-Info "Installing official signed Python 3.12 via Microsoft winget (Python.Python.3.12)..."
    & $winget.Source install --id Python.Python.3.12 --exact --source winget --accept-package-agreements --accept-source-agreements
    if ($LASTEXITCODE -ne 0) {
        throw "winget failed to install Python.Python.3.12 (exit code $LASTEXITCODE)."
    }

    Refresh-SessionPath
    $py = Find-ValidPython
    if (-not $py) {
        throw "Python 3.12 installed, but python.exe with Tkinter could not be located yet. Please open a new terminal and re-run."
    }
    Write-Ok "Installed official Python: $py"
    return $py
}

function Resolve-ReleaseTag([string]$Requested) {
    if ($Requested -and $Requested -ne "latest") {
        if ($Requested.StartsWith("v")) { return $Requested }
        return "v$Requested"
    }
    $apiUrl = "https://api.github.com/repos/$RepoOwner/$RepoName/releases/latest"
    $headers = @{ "User-Agent" = "vramfit-windows-installer" }
    Write-Info "Querying latest release tag from GitHub..."
    $resp = Invoke-RestMethod -Uri $apiUrl -Headers $headers -TimeoutSec 20
    if (-not $resp.tag_name) {
        throw "Could not resolve latest release tag from $apiUrl"
    }
    return [string]$resp.tag_name
}

function Verify-Sha256([string]$FilePath, [string]$SumsFilePath, [string]$ExpectedFilename) {
    $lines = Get-Content -Path $SumsFilePath -Encoding UTF8
    $expectedHash = $null
    foreach ($line in $lines) {
        if ($line -match "^\s*([0-9a-fA-F]{64})\s+\*?(.+?)\s*$") {
            $hash = $Matches[1].ToLowerInvariant()
            $fname = $Matches[2].Trim()
            if ($fname -eq $ExpectedFilename) {
                $expectedHash = $hash
                break
            }
        }
    }
    if (-not $expectedHash) {
        throw "Security check failed: $ExpectedFilename not listed in SHA256SUMS.txt"
    }
    $actualHash = (Get-FileHash -Path $FilePath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actualHash -ne $expectedHash) {
        throw "Security check failed: SHA-256 mismatch for $ExpectedFilename (expected $expectedHash, got $actualHash)"
    }
    Write-Ok "SHA-256 verified ($ExpectedFilename): $actualHash"
}

function Extract-SafeArchive([string]$PythonExe, [string]$ArchivePath, [string]$DestDir, [string]$TempDir) {
    # Write helper script to temp file (avoids PowerShell 5.1 stripping quotes in -c arguments)
    $helperPath = Join-Path $TempDir "safe_extract.py"
    @'
import sys, tarfile
from pathlib import Path

archive = Path(sys.argv[1])
dest = Path(sys.argv[2]).resolve()
dest.mkdir(parents=True, exist_ok=True)

with tarfile.open(archive, "r:gz") as tf:
    for m in tf.getmembers():
        if m.issym() or m.islnk() or m.isdev():
            raise RuntimeError(f"Unsafe tar member type rejected: {m.name}")
        target = (dest / m.name).resolve()
        if dest != target and dest not in target.parents:
            raise RuntimeError(f"Tar path traversal rejected: {m.name}")
    tf.extractall(dest)
'@ | Set-Content -Path $helperPath -Encoding ASCII
    & $PythonExe $helperPath $ArchivePath $DestDir
    if ($LASTEXITCODE -ne 0) {
        throw "Failed extracting archive $ArchivePath safely."
    }
}

function Ensure-OptionalLlmRuntime {
    $hasOllama = [bool](Get-Command "ollama" -ErrorAction SilentlyContinue)
    $hasLlama = [bool](Get-Command "llama-server" -ErrorAction SilentlyContinue)
    if ($hasOllama -or $hasLlama) {
        if ($hasOllama) { Write-Ok "Detected local LLM runtime: Ollama" }
        if ($hasLlama)  { Write-Ok "Detected local LLM runtime: llama-server" }
        return
    }

    $shouldInstall = $InstallOllama.IsPresent
    if (-not $shouldInstall -and -not $NoPrompt) {
        Write-Host ""
        $ans = Read-Host "No local LLM server (Ollama / llama-server) detected. Install official Ollama via winget? [y/N]"
        if ($ans -match "^[yYeE]") {
            $shouldInstall = $true
        }
    }

    if ($shouldInstall) {
        $winget = Get-Command "winget" -ErrorAction SilentlyContinue
        if (-not $winget) {
            Write-Warn "winget not found; install Ollama manually from https://ollama.com/download"
            return
        }
        Write-Info "Installing official Ollama via winget (Ollama.Ollama)..."
        & $winget.Source install --id Ollama.Ollama --exact --source winget --accept-package-agreements --accept-source-agreements
        if ($LASTEXITCODE -eq 0) {
            Refresh-SessionPath
            Write-Ok "Installed Ollama."
        } else {
            Write-Warn "Ollama installation returned exit code $LASTEXITCODE (continuing)."
        }
    } else {
        Write-Info "Tip: Install Ollama (winget install Ollama.Ollama) or llama.cpp anytime to profile models."
    }
}

# === MAIN ===
Write-Host ""
Write-Host "==========================================================" -ForegroundColor DarkCyan
Write-Host " vramfit - Secure Windows Installer (Verified + No UAC)"    -ForegroundColor White
Write-Host "==========================================================" -ForegroundColor DarkCyan

$pythonExe = Ensure-Python
$pythonDir = Split-Path -Parent $pythonExe
$pythonwExe = Join-Path $pythonDir "pythonw.exe"
if (-not (Test-Path $pythonwExe)) {
    $pythonwExe = $pythonExe
}

$tmpRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("vramfit-install-" + [Guid]::NewGuid().ToString("N").Substring(0, 8))
New-Item -ItemType Directory -Force -Path $tmpRoot | Out-Null

try {
    $archivePath = $null
    if ($LocalArchive) {
        if (-not (Test-Path $LocalArchive)) {
            throw "LocalArchive not found: $LocalArchive"
        }
        $archivePath = (Resolve-Path $LocalArchive).Path
        Write-Info "Installing from local archive: $archivePath"
    } else {
        $tag = Resolve-ReleaseTag $Version
        $verNum = $tag.TrimStart("v")
        $archiveName = "vramfit-$verNum.tar.gz"
        $baseUrl = "https://github.com/$RepoOwner/$RepoName/releases/download/$tag"
        $archivePath = Join-Path $tmpRoot $archiveName
        $sumsPath = Join-Path $tmpRoot "SHA256SUMS.txt"

        Write-Info "Downloading $archiveName ($tag) from GitHub Releases..."
        Invoke-WebRequest -Uri "$baseUrl/$archiveName" -OutFile $archivePath -UseBasicParsing
        Invoke-WebRequest -Uri "$baseUrl/SHA256SUMS.txt" -OutFile $sumsPath -UseBasicParsing
        Verify-Sha256 -FilePath $archivePath -SumsFilePath $sumsPath -ExpectedFilename $archiveName
    }

    $extractDir = Join-Path $tmpRoot "extracted"
    Extract-SafeArchive -PythonExe $pythonExe -ArchivePath $archivePath -DestDir $extractDir -TempDir $tmpRoot

    $pkgRoot = Get-ChildItem -Path $extractDir -Directory | Where-Object {
        Test-Path (Join-Path $_.FullName "vramfit\__init__.py")
    } | Select-Object -First 1
    if (-not $pkgRoot) {
        throw "Invalid vramfit archive: vramfit/__init__.py not found."
    }

    if (Test-Path $AppDir) {
        Remove-Item -Recurse -Force $AppDir
    }
    New-Item -ItemType Directory -Force -Path $AppDir | Out-Null
    New-Item -ItemType Directory -Force -Path $BinDir | Out-Null

    Copy-Item -Recurse -Force (Join-Path $pkgRoot.FullName "vramfit") (Join-Path $AppDir "vramfit")
    $srcAssets = Join-Path $pkgRoot.FullName "assets"
    if (Test-Path $srcAssets) {
        Copy-Item -Recurse -Force $srcAssets (Join-Path $AppDir "assets")
    }
    $srcLicense = Join-Path $pkgRoot.FullName "LICENSE"
    if (Test-Path $srcLicense) {
        Copy-Item -Force $srcLicense (Join-Path $AppDir "LICENSE")
    }

    # Tiny zero-console Python HUD launcher invoked directly by signed pythonw.exe
    $hudLauncher = Join-Path $AppDir "launch_hud.pyw"
    @'
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from vramfit.hud import main

if __name__ == "__main__":
    raise SystemExit(main())
'@ | Set-Content -Path $hudLauncher -Encoding UTF8

    # CLI & HUD wrappers in %LOCALAPPDATA%\vramfit\bin
    $cliCmd = Join-Path $BinDir "vramfit.cmd"
    @"
@echo off
setlocal
set "PYTHONUTF8=1"
set "PYTHONPATH=$AppDir;%PYTHONPATH%"
"$pythonExe" -m vramfit.cli %*
"@ | Set-Content -Path $cliCmd -Encoding ASCII

    $hudCmd = Join-Path $BinDir "vramfit-hud.cmd"
    @"
@echo off
setlocal
set "PYTHONUTF8=1"
start "" "$pythonwExe" "$hudLauncher" %*
"@ | Set-Content -Path $hudCmd -Encoding ASCII

    Add-ToUserPath $BinDir

    # Start Menu shortcut -> directly invokes PSF-signed pythonw.exe (zero SmartScreen warning)
    try {
        $shell = New-Object -ComObject WScript.Shell
        $sc = $shell.CreateShortcut($ShortcutPath)
        $sc.TargetPath = $pythonwExe
        $sc.Arguments = "`"$hudLauncher`""
        $sc.WorkingDirectory = $AppDir
        $sc.Description = "vramfit Desktop VRAM & LLM Performance HUD"
        $icoPath = Join-Path $AppDir "assets\logo.ico"
        if (Test-Path $icoPath) {
            $sc.IconLocation = $icoPath
        }
        $sc.Save()
        Write-Ok "Created Start Menu shortcut: vramfit HUD (signed pythonw.exe)"
    } catch {
        Write-Warn "Could not create Start Menu shortcut: $_"
    }

    Write-Ok "Installed vramfit to $AppDir"
    Ensure-OptionalLlmRuntime

    Write-Host ""
    Write-Info "Running hardware probe (vramfit --probe)..."
    & $cliCmd --probe

    Write-Host ""
    Write-Ok "All done! Launch 'vramfit HUD' from the Start Menu, or run 'vramfit --probe' / 'vramfit-hud' in Terminal."
} finally {
    if (Test-Path $tmpRoot) {
        Remove-Item -Recurse -Force $tmpRoot -ErrorAction SilentlyContinue
    }
}
