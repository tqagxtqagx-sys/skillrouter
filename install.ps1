<#
.SYNOPSIS
  Verified Windows installer for SkillRouter (`skillrouter.exe`) and `skillctl` (`skillctl.pyz` + `skillctl.cmd`).

.DESCRIPTION
  Downloads the pinned SkillRouter Windows release archive (`skillrouter_windows_amd64.zip`)
  and `checksums.txt`, enforces mandatory SHA-256 verification before extraction, and installs
  `skillrouter.exe` and `skillctl` into `%LOCALAPPDATA%\skillrouter\bin` by default.

  PATH policy: prints PATH setup instructions only by default. Pass `-AddToPath` explicitly
  to append the install directory to the current User PATH environment variable.

.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Version v0.8.0 -AddToPath
#>

[CmdletBinding()]
param(
    [string]$Version = "v0.7.2",
    [string]$InstallDir = "",
    [string]$Repo = "tqagxtqagx-sys/skillrouter",
    [string]$ReleaseBaseUrl = "",
    [switch]$AddToPath,
    [switch]$FromSource
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

# Ensure TLS 1.2+ on older Windows PowerShell 5.1 hosts.
try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
} catch {
    # PowerShell 7+ manages TLS automatically.
}

if ([string]::IsNullOrWhiteSpace($Version)) {
    throw "A pinned release version (for example, v0.7.2) is required; refusing floating install."
}
$TrimmedVersion = $Version.Trim()
if ($TrimmedVersion.Equals("latest", [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "Floating '-Version latest' is not allowed in install.ps1; specify a pinned release tag such as -Version v0.7.2."
}
if ($TrimmedVersion -notmatch '^v?[0-9]+\.[0-9]+\.[0-9]+([.-][0-9A-Za-z.-]+)?$') {
    throw "Invalid version format '$TrimmedVersion'. Expected a pinned semantic version tag such as v0.7.2."
}
$Tag = if ($TrimmedVersion.StartsWith("v")) { $TrimmedVersion } else { "v$TrimmedVersion" }

if ([string]::IsNullOrWhiteSpace($InstallDir)) {
    if (-not [string]::IsNullOrWhiteSpace($env:SKILLROUTER_INSTALL_DIR)) {
        $InstallDir = $env:SKILLROUTER_INSTALL_DIR
    } else {
        $LocalAppData = $env:LOCALAPPDATA
        if ([string]::IsNullOrWhiteSpace($LocalAppData)) {
            $LocalAppData = Join-Path ([Environment]::GetFolderPath("LocalApplicationData")) ""
        }
        if ([string]::IsNullOrWhiteSpace($LocalAppData)) {
            throw "Could not resolve %LOCALAPPDATA%; pass -InstallDir explicitly."
        }
        $InstallDir = Join-Path (Join-Path $LocalAppData "skillrouter") "bin"
    }
}

if ([string]::IsNullOrWhiteSpace($ReleaseBaseUrl) -and -not [string]::IsNullOrWhiteSpace($env:SKILLROUTER_RELEASE_BASE_URL)) {
    $ReleaseBaseUrl = $env:SKILLROUTER_RELEASE_BASE_URL
}

function Write-SkillctlCmdWrapper {
    param(
        [Parameter(Mandatory = $true)][string]$DestinationPath,
        [Parameter(Mandatory = $true)][string]$TargetFilename
    )
    $Lines = @(
        "@echo off",
        "setlocal",
        'py -3 -c "import sys" >nul 2>nul',
        "if %errorlevel%==0 (",
        "  py -3 -B `"%~dp0$TargetFilename`" %*",
        "  exit /b %errorlevel%",
        ")",
        'python -c "import sys" >nul 2>nul',
        "if %errorlevel%==0 (",
        "  python -B `"%~dp0$TargetFilename`" %*",
        "  exit /b %errorlevel%",
        ")",
        'python3 -c "import sys" >nul 2>nul',
        "if %errorlevel%==0 (",
        "  python3 -B `"%~dp0$TargetFilename`" %*",
        "  exit /b %errorlevel%",
        ")",
        "echo error: Python 3.10+ is required to run skillctl. 1>&2",
        "exit /b 1"
    )
    $Content = ($Lines -join "`r`n") + "`r`n"
    [System.IO.File]::WriteAllText($DestinationPath, $Content, [System.Text.Encoding]::ASCII)
}

function Invoke-AssetDownload {
    param(
        [Parameter(Mandatory = $true)][string]$SourceUri,
        [Parameter(Mandatory = $true)][string]$DestinationPath
    )
    if ($SourceUri.StartsWith("file://", [System.StringComparison]::OrdinalIgnoreCase)) {
        $Parsed = [System.Uri]$SourceUri
        $LocalSrc = $Parsed.LocalPath
        if (-not (Test-Path -LiteralPath $LocalSrc -PathType Leaf)) {
            throw "Local release file not found: $LocalSrc"
        }
        Copy-Item -LiteralPath $LocalSrc -Destination $DestinationPath -Force
        return
    }
    if (Test-Path -LiteralPath $SourceUri -PathType Leaf) {
        Copy-Item -LiteralPath $SourceUri -Destination $DestinationPath -Force
        return
    }
    $Headers = @{}
    if (-not [string]::IsNullOrWhiteSpace($env:GITHUB_TOKEN) -and $SourceUri.StartsWith("https://github.com/", [System.StringComparison]::OrdinalIgnoreCase)) {
        $Headers["Authorization"] = "Bearer $($env:GITHUB_TOKEN)"
    }
    Invoke-WebRequest -Uri $SourceUri -OutFile $DestinationPath -Headers $Headers -UseBasicParsing
}

function Find-PythonCommand {
    $Candidates = @(
        @{ Exe = "py"; Args = @("-3") },
        @{ Exe = "python"; Args = @() },
        @{ Exe = "python3"; Args = @() }
    )
    foreach ($Cand in $Candidates) {
        $Cmd = Get-Command $Cand.Exe -ErrorAction SilentlyContinue
        if ($null -eq $Cmd) { continue }
        if ($Cmd.Source -and $Cmd.Source.ToLowerInvariant().Contains("\microsoft\windowsapps\")) {
            continue
        }
        try {
            $CheckArgs = @($Cand.Args) + @("-c", "import sys")
            $null = & $Cmd.Source @CheckArgs 2>$null
            if ($LASTEXITCODE -eq 0) {
                return @{ Exe = $Cmd.Source; Args = $Cand.Args }
            }
        } catch {
            continue
        }
    }
    return $null
}

function Test-DirInPathString {
    param(
        [string]$PathValue,
        [string]$TargetDir
    )
    if ([string]::IsNullOrWhiteSpace($PathValue)) { return $false }
    $NormTarget = $TargetDir.TrimEnd('\', '/').ToLowerInvariant()
    foreach ($Part in ($PathValue -split ';')) {
        if ([string]::IsNullOrWhiteSpace($Part)) { continue }
        if ($Part.Trim().TrimEnd('\', '/').ToLowerInvariant() -eq $NormTarget) {
            return $true
        }
    }
    return $false
}

$Arch = ""
if (-not [string]::IsNullOrWhiteSpace($env:PROCESSOR_ARCHITECTURE)) {
    $Arch = $env:PROCESSOR_ARCHITECTURE.ToLowerInvariant()
}
if ([string]::IsNullOrWhiteSpace($Arch)) {
    try {
        $Arch = [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture.ToString().ToLowerInvariant()
    } catch {
        $Arch = "amd64"
    }
}
if ($Arch -notin @("x64", "amd64") -and -not $FromSource) {
    throw "Prebuilt Windows archives currently support amd64 (x64); detected '$Arch'. Use -FromSource with Go 1.25+ to build locally."
}

$AssetName = "skillrouter_windows_amd64.zip"
$ScriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { (Get-Location).Path }
$TempRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("skillrouter-install-" + [System.Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $TempRoot -Force | Out-Null

try {
    $StageInstall = Join-Path $TempRoot "stage-install"
    New-Item -ItemType Directory -Path $StageInstall -Force | Out-Null

    $InstalledSkillctlKind = ""

    if ($FromSource) {
        $GoCmd = Get-Command "go" -ErrorAction SilentlyContinue
        if ($null -eq $GoCmd) {
            throw "Go 1.25+ is required for -FromSource builds."
        }
        $MainGo = Join-Path (Join-Path (Join-Path $ScriptDir "cmd") "skillrouter") "main.go"
        if (-not (Test-Path -LiteralPath $MainGo -PathType Leaf)) {
            throw "Local Go source not found at $MainGo."
        }
        Write-Host "Building SkillRouter from local Go source..."
        $OldCgo = $env:CGO_ENABLED
        $env:CGO_ENABLED = "0"
        try {
            Push-Location $ScriptDir
            try {
                & $GoCmd.Source build -trimpath "-ldflags=-s -w" -o (Join-Path $StageInstall "skillrouter.exe") ./cmd/skillrouter
                if ($LASTEXITCODE -ne 0) {
                    throw "go build failed with exit code $LASTEXITCODE"
                }
            } finally {
                Pop-Location
            }
        } finally {
            if ($null -eq $OldCgo) { Remove-Item Env:CGO_ENABLED -ErrorAction SilentlyContinue } else { $env:CGO_ENABLED = $OldCgo }
        }

        $BuilderPy = Join-Path (Join-Path $ScriptDir "tools") "build_skillctl_zipapp.py"
        $PkgDir = Join-Path (Join-Path $ScriptDir "tools") "skillctl_pkg"
        if ((Test-Path -LiteralPath $BuilderPy -PathType Leaf) -and (Test-Path -LiteralPath (Join-Path $PkgDir "__init__.py") -PathType Leaf)) {
            $PyInfo = Find-PythonCommand
            if ($null -eq $PyInfo) {
                Write-Warning "Python 3.10+ not found; skipped building skillctl.pyz CLI."
            } else {
                $BuildArgs = @($PyInfo.Args) + @(
                    "-B", $BuilderPy,
                    "--pkg-dir", $PkgDir,
                    "--output", (Join-Path $StageInstall "skillctl.pyz"),
                    "--cmd-output", (Join-Path $StageInstall "skillctl.cmd")
                )
                & $PyInfo.Exe @BuildArgs
                if ($LASTEXITCODE -ne 0) {
                    throw "build_skillctl_zipapp.py failed with exit code $LASTEXITCODE"
                }
                $InstalledSkillctlKind = "zipapp"
            }
        }
    } else {
        $Base = if ([string]::IsNullOrWhiteSpace($ReleaseBaseUrl)) {
            "https://github.com/$Repo/releases"
        } else {
            $ReleaseBaseUrl.TrimEnd('/')
        }

        if ($Base.StartsWith("http://", [System.StringComparison]::OrdinalIgnoreCase) -or
            $Base.StartsWith("https://", [System.StringComparison]::OrdinalIgnoreCase) -or
            $Base.StartsWith("file://", [System.StringComparison]::OrdinalIgnoreCase)) {
            $AssetUrl = "$Base/download/$Tag/$AssetName"
            $SumsUrl = "$Base/download/$Tag/checksums.txt"
        } else {
            $LocalTagDir = Join-Path (Join-Path $Base "download") $Tag
            $AssetUrl = Join-Path $LocalTagDir $AssetName
            $SumsUrl = Join-Path $LocalTagDir "checksums.txt"
        }

        $ZipPath = Join-Path $TempRoot $AssetName
        $SumsPath = Join-Path $TempRoot "checksums.txt"

        Invoke-AssetDownload -SourceUri $AssetUrl -DestinationPath $ZipPath
        Invoke-AssetDownload -SourceUri $SumsUrl -DestinationPath $SumsPath

        # Mandatory fail-closed SHA-256 verification against checksums.txt
        $ExpectedSha = ""
        foreach ($Line in (Get-Content -LiteralPath $SumsPath -Encoding UTF8)) {
            $Trimmed = $Line.Trim()
            if ([string]::IsNullOrWhiteSpace($Trimmed)) { continue }
            if ($Trimmed -match '^([0-9a-fA-F]{64})\s+\*?(.+)$') {
                $HashCandidate = $Matches[1].ToLowerInvariant()
                $FileCandidate = $Matches[2].Trim()
                if ($FileCandidate -eq $AssetName) {
                    $ExpectedSha = $HashCandidate
                    break
                }
            }
        }
        if ([string]::IsNullOrWhiteSpace($ExpectedSha)) {
            throw "Entry '$AssetName' missing from checksums.txt; aborting installation."
        }

        $ActualSha = (Get-FileHash -LiteralPath $ZipPath -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($ActualSha -ne $ExpectedSha) {
            throw "SHA-256 checksum mismatch for ${AssetName}! Expected $ExpectedSha, got $ActualSha."
        }

        $ExtractDir = Join-Path $TempRoot "extract"
        Expand-Archive -LiteralPath $ZipPath -DestinationPath $ExtractDir -Force

        $ExtractedBin = Join-Path $ExtractDir "skillrouter.exe"
        if (-not (Test-Path -LiteralPath $ExtractedBin -PathType Leaf)) {
            throw "'skillrouter.exe' missing inside verified archive '$AssetName'."
        }
        Copy-Item -LiteralPath $ExtractedBin -Destination (Join-Path $StageInstall "skillrouter.exe") -Force

        $ExtractedPyz = Join-Path $ExtractDir "skillctl.pyz"
        $ExtractedCmd = Join-Path $ExtractDir "skillctl.cmd"
        $ExtractedLegacyPy = Join-Path $ExtractDir "skillctl.py"

        if (Test-Path -LiteralPath $ExtractedPyz -PathType Leaf) {
            Copy-Item -LiteralPath $ExtractedPyz -Destination (Join-Path $StageInstall "skillctl.pyz") -Force
            if (Test-Path -LiteralPath $ExtractedCmd -PathType Leaf) {
                Copy-Item -LiteralPath $ExtractedCmd -Destination (Join-Path $StageInstall "skillctl.cmd") -Force
            } else {
                Write-SkillctlCmdWrapper -DestinationPath (Join-Path $StageInstall "skillctl.cmd") -TargetFilename "skillctl.pyz"
            }
            $InstalledSkillctlKind = "zipapp"
        } elseif (Test-Path -LiteralPath $ExtractedLegacyPy -PathType Leaf) {
            Copy-Item -LiteralPath $ExtractedLegacyPy -Destination (Join-Path $StageInstall "skillctl.py") -Force
            Write-SkillctlCmdWrapper -DestinationPath (Join-Path $StageInstall "skillctl.cmd") -TargetFilename "skillctl.py"
            $InstalledSkillctlKind = "legacy"
        } else {
            Write-Warning "Neither skillctl.pyz nor skillctl.py was bundled in $AssetName; skipped installing skillctl CLI."
        }

        Write-Host "Verified SHA-256 ($($ActualSha.Substring(0, 12))...) for $AssetName ($Tag)."
    }

    # Commit staged files into target InstallDir only after verification succeeds.
    New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
    $DestBin = Join-Path $InstallDir "skillrouter.exe"
    Move-Item -LiteralPath (Join-Path $StageInstall "skillrouter.exe") -Destination $DestBin -Force
    Write-Host "Installed SkillRouter -> $DestBin"

    if ($InstalledSkillctlKind -eq "zipapp") {
        $DestPyz = Join-Path $InstallDir "skillctl.pyz"
        $DestCmd = Join-Path $InstallDir "skillctl.cmd"
        Move-Item -LiteralPath (Join-Path $StageInstall "skillctl.pyz") -Destination $DestPyz -Force
        Move-Item -LiteralPath (Join-Path $StageInstall "skillctl.cmd") -Destination $DestCmd -Force
        Write-Host "Installed skillctl CLI -> $DestCmd ($DestPyz)"
    } elseif ($InstalledSkillctlKind -eq "legacy") {
        $DestPy = Join-Path $InstallDir "skillctl.py"
        $DestCmd = Join-Path $InstallDir "skillctl.cmd"
        Move-Item -LiteralPath (Join-Path $StageInstall "skillctl.py") -Destination $DestPy -Force
        Move-Item -LiteralPath (Join-Path $StageInstall "skillctl.cmd") -Destination $DestCmd -Force
        Write-Host "Installed skillctl CLI -> $DestCmd ($DestPy)"
    }

    $InstalledVer = "unknown"
    try {
        $VerOut = & $DestBin --version 2>$null
        if ($LASTEXITCODE -eq 0 -and -not [string]::IsNullOrWhiteSpace($VerOut)) {
            $InstalledVer = ($VerOut | Select-Object -First 1).ToString().Trim()
        }
    } catch {
        # Best-effort version display
    }
    Write-Host "Verified binary: $DestBin (version $InstalledVer)"

    # PATH policy: print instructions only by default; modify User PATH only with explicit -AddToPath.
    $UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
    $InUserPath = Test-DirInPathString -PathValue $UserPath -TargetDir $InstallDir
    $InSessionPath = Test-DirInPathString -PathValue $env:Path -TargetDir $InstallDir

    if ($AddToPath) {
        if (-not $InUserPath) {
            $NewUserPath = if ([string]::IsNullOrWhiteSpace($UserPath)) {
                $InstallDir
            } else {
                $UserPath.TrimEnd(';') + ";" + $InstallDir
            }
            [Environment]::SetEnvironmentVariable("Path", $NewUserPath, "User")
            Write-Host "Added '$InstallDir' to your User PATH (explicit -AddToPath consented). Open a new terminal to use 'skillctl' and 'skillrouter' directly."
        } else {
            Write-Host "User PATH already contains '$InstallDir' (no changes made)."
        }
        if (-not $InSessionPath) {
            $env:Path = "$InstallDir;$env:Path"
        }
    } elseif (-not $InUserPath -and -not $InSessionPath) {
        Write-Host ""
        Write-Host "PATH was NOT modified (print-only default). To add '$InstallDir' to your User PATH later, either re-run with -AddToPath or run:"
        Write-Host "  `$u = ([string][Environment]::GetEnvironmentVariable('Path','User')).TrimEnd(';'); [Environment]::SetEnvironmentVariable('Path', (`$u + ';$InstallDir').TrimStart(';'), 'User')"
        Write-Host "Or invoke directly:"
        Write-Host "  & '$InstallDir\skillctl.cmd' doctor --strict"
    }

    Write-Host ""
    Write-Host "Next steps:"
    Write-Host "  & '$InstallDir\skillctl.cmd' init --library `"`$HOME\SkillLibrary`""
    Write-Host "  & '$InstallDir\skillctl.cmd' doctor --strict"
} finally {
    if (Test-Path -LiteralPath $TempRoot) {
        Remove-Item -LiteralPath $TempRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
}
