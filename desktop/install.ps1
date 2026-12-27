<#
.SYNOPSIS
    Install or update AiHead Cockpit for Windows from GitHub Releases.

.DESCRIPTION
    Downloads the official Windows x64 NSIS installer and SHA256SUMS.txt from
    GitHub Releases, verifies the SHA-256 checksum, stops any running AiHead
    Cockpit processes, runs the installer silently, and launches the app.

    Compatible with Windows PowerShell 5.1+ and PowerShell 7+.
    Supports direct execution and piped invocation:
      irm https://raw.githubusercontent.com/pank85/AiHead-Orchestrator/main/desktop/install.ps1 | iex

.PARAMETER Version
    Release tag or version to install (e.g. 'latest', 'v0.6.2', or '0.6.2').
    Defaults to 'latest'.

.PARAMETER Force
    Reinstall even if the installed version already matches the target version.

.PARAMETER NoLaunch
    Do not launch AiHead Cockpit after installation completes.
#>
[CmdletBinding()]
param(
    [string]$Version = 'latest',
    [switch]$Force,
    [switch]$NoLaunch
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$Repo = 'pank85/AiHead-Orchestrator'
$ProductName = 'AiHead Cockpit'

function Get-OptionalProperty {
    param(
        [Parameter(Mandatory = $true)]
        $Object,
        [Parameter(Mandatory = $true)]
        [string]$Name
    )
    if ($null -eq $Object) {
        return $null
    }
    $prop = $Object.PSObject.Properties[$Name]
    if ($null -ne $prop) {
        return $prop.Value
    }
    return $null
}

function Get-InstalledAppInfo {
    $regPaths = @(
        'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*',
        'HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*',
        'HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*'
    )

    foreach ($regPath in $regPaths) {
        $entries = @(Get-ItemProperty -Path $regPath -ErrorAction SilentlyContinue)
        foreach ($entry in $entries) {
            $displayName = [string](Get-OptionalProperty -Object $entry -Name 'DisplayName')
            if ($displayName -eq $ProductName -or $displayName -like "$ProductName*") {
                $displayVersion = [string](Get-OptionalProperty -Object $entry -Name 'DisplayVersion')
                $installLocation = [string](Get-OptionalProperty -Object $entry -Name 'InstallLocation')
                $displayIcon = [string](Get-OptionalProperty -Object $entry -Name 'DisplayIcon')
                return [PSCustomObject]@{
                    DisplayName     = $displayName
                    DisplayVersion  = $displayVersion.Trim()
                    InstallLocation = $installLocation.Trim()
                    DisplayIcon     = $displayIcon.Trim()
                }
            }
        }
    }

    return $null
}

function Resolve-InstalledExecutable {
    $candidates = New-Object System.Collections.Generic.List[string]
    $exeNames = @('aihead-cockpit-desktop.exe', 'AiHead Cockpit.exe')

    $installed = Get-InstalledAppInfo
    if ($null -ne $installed) {
        if (-not [string]::IsNullOrWhiteSpace($installed.InstallLocation)) {
            foreach ($exeName in $exeNames) {
                $candidates.Add((Join-Path $installed.InstallLocation $exeName))
            }
        }
        if (-not [string]::IsNullOrWhiteSpace($installed.DisplayIcon)) {
            $iconPath = ($installed.DisplayIcon -split ',')[0].Trim().Trim('"')
            if ($iconPath.EndsWith('.exe', [System.StringComparison]::OrdinalIgnoreCase)) {
                $candidates.Add($iconPath)
            }
        }
    }

    $baseDirs = @()
    $localAppData = [Environment]::GetFolderPath('LocalApplicationData')
    if (-not [string]::IsNullOrWhiteSpace($localAppData)) {
        $baseDirs += (Join-Path $localAppData $ProductName)
    }
    $programFiles = [Environment]::GetFolderPath('ProgramFiles')
    if (-not [string]::IsNullOrWhiteSpace($programFiles)) {
        $baseDirs += (Join-Path $programFiles $ProductName)
    }
    $programFilesX86 = [Environment]::GetFolderPath('ProgramFilesX86')
    if (-not [string]::IsNullOrWhiteSpace($programFilesX86)) {
        $baseDirs += (Join-Path $programFilesX86 $ProductName)
    }

    foreach ($dir in $baseDirs) {
        foreach ($exeName in $exeNames) {
            $candidates.Add((Join-Path $dir $exeName))
        }
    }

    foreach ($candidate in $candidates) {
        if (-not [string]::IsNullOrWhiteSpace($candidate) -and (Test-Path -LiteralPath $candidate -PathType Leaf)) {
            return $candidate
        }
    }

    return $null
}

function Find-ExpectedSha256 {
    param(
        [Parameter(Mandatory = $true)]
        [string]$SumsPath,
        [Parameter(Mandatory = $true)]
        [string]$AssetName
    )

    $normalizedTarget = ($AssetName -replace ' ', '.').ToLowerInvariant()
    $lines = @(Get-Content -LiteralPath $SumsPath)

    foreach ($line in $lines) {
        $trimmed = $line.Trim()
        if ([string]::IsNullOrWhiteSpace($trimmed)) {
            continue
        }
        if ($trimmed -match '^([0-9a-fA-F]{64})\s+\*?(.+)$') {
            $hash = $Matches[1].ToLowerInvariant()
            $fileName = $Matches[2].Trim()
            $normalizedEntry = ($fileName -replace ' ', '.').ToLowerInvariant()
            if ($fileName.Equals($AssetName, [System.StringComparison]::OrdinalIgnoreCase) -or $normalizedEntry -eq $normalizedTarget) {
                return $hash
            }
        }
    }

    return $null
}

function Stop-RunningCockpitProcesses {
    $processNames = @(
        'aihead-cockpit-desktop',
        'aihead-cockpit',
        'AiHead Cockpit'
    )

    $stoppedAny = $false
    foreach ($procName in $processNames) {
        $running = @(Get-Process -Name $procName -ErrorAction SilentlyContinue)
        if ($running.Count -gt 0) {
            Write-Host "Stopping running process: $procName"
            Stop-Process -Name $procName -ErrorAction SilentlyContinue
            $stoppedAny = $true
        }
    }

    if ($stoppedAny) {
        Start-Sleep -Milliseconds 750
    }
}

$originalProgressPreference = $ProgressPreference
$tempDir = $null

try {
    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    } catch {
        # Ignore if TLS 1.2 is already enforced by the runtime.
    }

    $ProgressPreference = 'SilentlyContinue'

    $apiHeaders = @{
        'User-Agent' = 'AiHead-Cockpit-Installer'
        'Accept'     = 'application/vnd.github+json'
    }
    $downloadHeaders = @{
        'User-Agent' = 'AiHead-Cockpit-Installer'
    }

    if ([string]::IsNullOrWhiteSpace($Version) -or $Version.Trim().Equals('latest', [System.StringComparison]::OrdinalIgnoreCase)) {
        $apiUrl = "https://api.github.com/repos/$Repo/releases/latest"
    } else {
        $tag = 'v' + $Version.Trim().TrimStart('v', 'V')
        $apiUrl = "https://api.github.com/repos/$Repo/releases/tags/$tag"
    }

    Write-Host "Checking GitHub Releases for $ProductName ($Version)..."
    $release = Invoke-RestMethod -Uri $apiUrl -Headers $apiHeaders -Method Get

    $releaseTag = [string](Get-OptionalProperty -Object $release -Name 'tag_name')
    if ([string]::IsNullOrWhiteSpace($releaseTag)) {
        throw "GitHub API response did not include a release tag_name."
    }
    $targetVersion = $releaseTag.TrimStart('v', 'V')

    $installed = Get-InstalledAppInfo
    if ($null -ne $installed -and -not [string]::IsNullOrWhiteSpace($installed.DisplayVersion)) {
        $installedVersion = $installed.DisplayVersion.TrimStart('v', 'V')
        if ($installedVersion -eq $targetVersion -and -not $Force) {
            Write-Host "Already up to date ($ProductName $targetVersion)."
            return
        }
        Write-Host "Updating $ProductName from $installedVersion to $targetVersion..."
    } else {
        Write-Host "Installing $ProductName $targetVersion..."
    }

    $assets = @(Get-OptionalProperty -Object $release -Name 'assets')
    $installerAsset = $null
    $sumsAsset = $null

    foreach ($asset in $assets) {
        $assetName = [string](Get-OptionalProperty -Object $asset -Name 'name')
        if ($assetName -like '*_x64-setup.exe') {
            $installerAsset = $asset
        } elseif ($assetName -eq 'SHA256SUMS.txt') {
            $sumsAsset = $asset
        }
    }

    if ($null -eq $installerAsset) {
        throw "Could not find a '*_x64-setup.exe' installer asset in release $releaseTag."
    }
    if ($null -eq $sumsAsset) {
        throw "Could not find 'SHA256SUMS.txt' in release $releaseTag. Aborting because checksum verification is required."
    }

    $installerUrl = [string](Get-OptionalProperty -Object $installerAsset -Name 'browser_download_url')
    $installerName = [string](Get-OptionalProperty -Object $installerAsset -Name 'name')
    $sumsUrl = [string](Get-OptionalProperty -Object $sumsAsset -Name 'browser_download_url')

    if ([string]::IsNullOrWhiteSpace($installerUrl) -or [string]::IsNullOrWhiteSpace($sumsUrl)) {
        throw "Release $releaseTag is missing download URLs for installer or SHA256SUMS.txt."
    }

    $baseTemp = $env:TEMP
    if ([string]::IsNullOrWhiteSpace($baseTemp)) {
        $baseTemp = [System.IO.Path]::GetTempPath()
    }
    $tempDir = Join-Path $baseTemp ("aihead-cockpit-install-" + [System.Guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $tempDir -Force | Out-Null

    $installerPath = Join-Path $tempDir $installerName
    $sumsPath = Join-Path $tempDir 'SHA256SUMS.txt'

    Write-Host "Downloading $installerName..."
    Invoke-WebRequest -Uri $installerUrl -OutFile $installerPath -Headers $downloadHeaders -UseBasicParsing

    Write-Host "Downloading SHA256SUMS.txt..."
    Invoke-WebRequest -Uri $sumsUrl -OutFile $sumsPath -Headers $downloadHeaders -UseBasicParsing

    Write-Host "Verifying SHA-256 checksum..."
    $expectedHash = Find-ExpectedSha256 -SumsPath $sumsPath -AssetName $installerName
    if ([string]::IsNullOrWhiteSpace($expectedHash)) {
        throw "No SHA-256 entry found for '$installerName' in SHA256SUMS.txt."
    }

    $actualHash = (Get-FileHash -LiteralPath $installerPath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actualHash -ne $expectedHash) {
        throw "SHA-256 checksum mismatch for '$installerName'. Expected: $expectedHash, Actual: $actualHash"
    }
    Write-Host "SHA-256 checksum verified."

    Stop-RunningCockpitProcesses

    Write-Host "Running silent installer..."
    $proc = Start-Process -FilePath $installerPath -ArgumentList '/S' -Wait -PassThru
    if ($proc.ExitCode -ne 0) {
        throw "Installer exited with code $($proc.ExitCode)."
    }

    Write-Host "$ProductName $targetVersion installed successfully."

    if (-not $NoLaunch) {
        $exePath = Resolve-InstalledExecutable
        if (-not [string]::IsNullOrWhiteSpace($exePath)) {
            Write-Host "Launching $ProductName..."
            Start-Process -FilePath $exePath
        } else {
            Write-Warning "Installed $ProductName, but could not locate the executable to launch automatically."
        }
    }
} finally {
    $ProgressPreference = $originalProgressPreference
    if (-not [string]::IsNullOrWhiteSpace($tempDir) -and (Test-Path -LiteralPath $tempDir)) {
        Remove-Item -LiteralPath $tempDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
