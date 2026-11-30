#Requires -Version 5
<#!
.SYNOPSIS
    Moves a running engram-mcp-bridge.exe out of the way during setup and puts it back on failure.
    Also removes stale bridge version folders and leftover %TEMP%\_MEI* extractions.
.DESCRIPTION
    Bridge processes belong to client sessions, so setup must not stop them. NTFS lets a
    running exe be renamed, which releases its file name for the new copy while the
    session keeps running from the renamed file. Only the exact image path under
    ArtifactDir is considered; a same-named exe elsewhere is ignored.
#>
param(
    [ValidateSet("", "Sidestep", "Restore", "Cleanup", "CleanupTemp", "CleanupBridgeVersions")][string]$Action = "",
    [string]$ArtifactDir = "",
    [string]$ManifestPath = "",
    [string]$BridgeRoot = "",
    [string]$KeepVersion = "",
    [string]$TempDir = "",
    [int]$MinAgeMinutes = 60
)

$ErrorActionPreference = "Stop"

if (-not ('EngramBridgeProcessNative' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.Text;
using System.Runtime.InteropServices;
public static class EngramBridgeProcessNative {
    [DllImport("kernel32.dll", SetLastError=true, CharSet=CharSet.Unicode)]
    public static extern bool QueryFullProcessImageName(IntPtr process, uint flags, StringBuilder path, ref uint size);
    [DllImport("kernel32.dll", SetLastError=true)]
    public static extern bool GetExitCodeProcess(IntPtr process, out uint code);
}
'@
}

$script:BridgeName = "engram-mcp-bridge.exe"

function Test-EngramBridgeRunning {
    param([Parameter(Mandatory)][string]$BridgePath)

    $target = [IO.Path]::GetFullPath($BridgePath)
    foreach ($process in @(Get-Process -Name ([IO.Path]::GetFileNameWithoutExtension($script:BridgeName)) -ErrorAction SilentlyContinue)) {
        try {
            # Pin the OS object before reading its image (PID reuse safe).
            $handle = $process.Handle
            $buffer = [Text.StringBuilder]::new(32768)
            [uint32]$size = $buffer.Capacity
            if (-not [EngramBridgeProcessNative]::QueryFullProcessImageName($handle, 0, $buffer, [ref]$size)) {
                throw 'Unable to query process image'
            }
            $processPath = [IO.Path]::GetFullPath($buffer.ToString())
            [uint32]$code = 0
            if (-not [EngramBridgeProcessNative]::GetExitCodeProcess($handle, [ref]$code)) {
                throw 'Unable to query process state'
            }
        } catch {
            if ($process.HasExited) { continue }
            throw "Cannot verify bridge process image (pid $($process.Id)): $($_.Exception.Message)"
        }
        if ($code -ne 259) { continue }
        if ([string]::Equals($processPath, $target, [StringComparison]::OrdinalIgnoreCase)) {
            return $true
        }
    }
    return $false
}

function Move-EngramRunningBridgeAside {
    param(
        [Parameter(Mandatory)][string]$ArtifactDir,
        [Parameter(Mandatory)][string]$ManifestPath
    )

    $bridge = [IO.Path]::GetFullPath((Join-Path $ArtifactDir $script:BridgeName))
    if (-not (Test-Path -LiteralPath $bridge -PathType Leaf)) {
        Write-Host "Bridge sidestep: no installed bridge at $bridge."
        return $null
    }
    if (-not (Test-EngramBridgeRunning -BridgePath $bridge)) {
        Write-Host "Bridge sidestep: bridge is not running; leaving it in place."
        return $null
    }

    $stamp = [DateTime]::Now
    do {
        $aside = "$bridge.$($stamp.ToString('yyyyMMddHHmmss')).old"
        $stamp = $stamp.AddSeconds(1)
    } while (Test-Path -LiteralPath $aside)

    Move-Item -LiteralPath $bridge -Destination $aside
    $manifestDir = Split-Path -Parent $ManifestPath
    if ($manifestDir -and -not (Test-Path -LiteralPath $manifestDir)) {
        $null = New-Item -ItemType Directory -Path $manifestDir -Force
    }
    [IO.File]::AppendAllText($ManifestPath, "$aside|$bridge`r`n", (New-Object Text.UTF8Encoding($false)))
    Write-Host "Bridge sidestep: renamed running bridge to $aside"
    return $aside
}

function Restore-EngramBridgeAside {
    param([Parameter(Mandatory)][string]$ManifestPath)

    if (-not (Test-Path -LiteralPath $ManifestPath)) {
        Write-Host "Bridge restore: nothing to restore."
        return
    }
    foreach ($line in @(Get-Content -LiteralPath $ManifestPath -Encoding UTF8)) {
        if (-not $line -or -not $line.Contains('|')) { continue }
        $parts = $line.Split([char[]]'|', 2)
        $aside = $parts[0]
        $original = $parts[1]
        if (-not (Test-Path -LiteralPath $aside -PathType Leaf)) {
            Write-Host "Bridge restore: renamed file is gone, skipping: $aside"
            continue
        }
        if (Test-Path -LiteralPath $original) {
            Write-Host "Bridge restore: original already exists, not restoring: $original (kept $aside)"
            continue
        }
        try {
            Move-Item -LiteralPath $aside -Destination $original
            Write-Host "Bridge restore: restored $original"
        } catch {
            Write-Host "Bridge restore: could not restore ${original}: $($_.Exception.Message)"
        }
    }
    Remove-Item -LiteralPath $ManifestPath -Force -ErrorAction SilentlyContinue
}

function Remove-EngramBridgeAsideFiles {
    param([Parameter(Mandatory)][string]$ArtifactDir)

    $root = [IO.Path]::GetFullPath($ArtifactDir)
    if (-not (Test-Path -LiteralPath $root -PathType Container)) { return }
    foreach ($file in @(Get-ChildItem -LiteralPath $root -Filter "$($script:BridgeName).*.old" -File -ErrorAction SilentlyContinue)) {
        if ($file.Name -notmatch '^engram-mcp-bridge\.exe\.\d{14}\.old$') { continue }
        try {
            Remove-Item -LiteralPath $file.FullName -Force
            Write-Host "Bridge cleanup: removed $($file.FullName)"
        } catch {
            Write-Host "Bridge cleanup: still in use, kept $($file.FullName)"
        }
    }
}

# Any running engram-mcp-bridge.exe whose image lives under $Directory (client sessions
# run the onedir bridge from {app}\bridge\<version>\; a folder in use must not be deleted).
function Test-EngramBridgeRunningUnder {
    param([Parameter(Mandatory)][string]$Directory)

    $prefix = [IO.Path]::GetFullPath($Directory).TrimEnd('\') + '\'
    foreach ($process in @(Get-Process -Name ([IO.Path]::GetFileNameWithoutExtension($script:BridgeName)) -ErrorAction SilentlyContinue)) {
        try {
            $handle = $process.Handle
            $buffer = [Text.StringBuilder]::new(32768)
            [uint32]$size = $buffer.Capacity
            if (-not [EngramBridgeProcessNative]::QueryFullProcessImageName($handle, 0, $buffer, [ref]$size)) {
                throw 'Unable to query process image'
            }
            $processPath = [IO.Path]::GetFullPath($buffer.ToString())
        } catch {
            if ($process.HasExited) { continue }
            # Cannot prove it is elsewhere: treat as running so nothing in use is deleted.
            return $true
        }
        if ($processPath.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)) { return $true }
    }
    return $false
}

# Delete bridge version folders other than the current one that no session runs from.
function Remove-EngramOldBridgeVersions {
    param(
        [Parameter(Mandatory)][string]$BridgeRoot,
        [Parameter(Mandatory)][string]$KeepVersion
    )

    $root = [IO.Path]::GetFullPath($BridgeRoot)
    if (-not (Test-Path -LiteralPath $root -PathType Container)) { return }
    foreach ($dir in @(Get-ChildItem -LiteralPath $root -Directory -ErrorAction SilentlyContinue)) {
        if ([string]::Equals($dir.Name, $KeepVersion, [StringComparison]::OrdinalIgnoreCase)) { continue }
        # Only folders this installer made (they carry the bridge exe or bridge.json).
        if (-not ((Test-Path -LiteralPath (Join-Path $dir.FullName $script:BridgeName) -PathType Leaf) -or
                  (Test-Path -LiteralPath (Join-Path $dir.FullName 'bridge.json') -PathType Leaf))) { continue }
        if (Test-EngramBridgeRunningUnder -Directory $dir.FullName) {
            Write-Host "Bridge versions: in use, kept $($dir.FullName)"
            continue
        }
        try {
            Remove-Item -LiteralPath $dir.FullName -Recurse -Force
            Write-Host "Bridge versions: removed $($dir.FullName)"
        } catch {
            Write-Host "Bridge versions: could not remove $($dir.FullName): $($_.Exception.Message)"
        }
    }
}

# Delete leftover PyInstaller onefile extraction folders of the (old) onefile bridge.
# A folder qualifies only when it is _MEI<digits>, holds an mcp-*.dist-info directory,
# is older than $MinAgeMinutes and its versioned python3NN.dll (plus _ctypes.pyd/_ssl.pyd when
# present) can be opened exclusively (proof that no running process uses it, so another app's
# live extraction is never broken). No versioned DLL means in use (skip).
function Remove-EngramStaleMeiFolders {
    param(
        [string]$TempDir = "",
        [int]$MinAgeMinutes = 60
    )

    if (-not $TempDir) { $TempDir = [IO.Path]::GetTempPath() }
    if (-not (Test-Path -LiteralPath $TempDir -PathType Container)) { return }
    $now = [DateTime]::UtcNow
    foreach ($dir in @(Get-ChildItem -LiteralPath $TempDir -Directory -Filter '_MEI*' -ErrorAction SilentlyContinue)) {
        try {
            if ($dir.Name -notmatch '^_MEI\d+$') { continue }
            if (-not (Get-ChildItem -LiteralPath $dir.FullName -Directory -Filter 'mcp-*.dist-info' -ErrorAction SilentlyContinue | Select-Object -First 1)) { continue }
            $newest = if ($dir.LastWriteTimeUtc -gt $dir.CreationTimeUtc) { $dir.LastWriteTimeUtc } else { $dir.CreationTimeUtc }
            if (($now - $newest).TotalMinutes -lt $MinAgeMinutes) { continue }
            # python3.dll (stable-ABI forwarder) is usually not loaded; probe the versioned DLL.
            $versioned = @(Get-ChildItem -LiteralPath $dir.FullName -File -Filter 'python3*.dll' -ErrorAction SilentlyContinue | Where-Object { $_.Name -match '^python3\d+\.dll$' })
            if ($versioned.Count -eq 0) { continue }
            $probes = @($versioned | ForEach-Object { $_.FullName })
            foreach ($extra in @('_ctypes.pyd', '_ssl.pyd')) {
                $extraPath = Join-Path $dir.FullName $extra
                if (Test-Path -LiteralPath $extraPath -PathType Leaf) { $probes += $extraPath }
            }
            $inUse = $false
            foreach ($probe in $probes) {
                try {
                    $stream = [IO.File]::Open($probe, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::None)
                    $stream.Dispose()
                } catch {
                    $inUse = $true
                    break
                }
            }
            if ($inUse) { continue }
            Remove-Item -LiteralPath $dir.FullName -Recurse -Force -ErrorAction Stop
            Write-Host "Temp cleanup: removed $($dir.FullName)"
        } catch {
            Write-Host "Temp cleanup: kept $($dir.FullName): $($_.Exception.Message)"
        }
    }
}

if ($MyInvocation.InvocationName -ne ".") {
    switch ($Action) {
        "Sidestep" {
            if (-not $ArtifactDir -or -not $ManifestPath) { throw "ArtifactDir and ManifestPath are required." }
            $null = Move-EngramRunningBridgeAside -ArtifactDir $ArtifactDir -ManifestPath $ManifestPath
        }
        "Restore" {
            if (-not $ManifestPath) { throw "ManifestPath is required." }
            Restore-EngramBridgeAside -ManifestPath $ManifestPath
        }
        "Cleanup" {
            if (-not $ArtifactDir) { throw "ArtifactDir is required." }
            Remove-EngramBridgeAsideFiles -ArtifactDir $ArtifactDir
        }
        "CleanupTemp" {
            try { Remove-EngramStaleMeiFolders -TempDir $TempDir -MinAgeMinutes $MinAgeMinutes }
            catch { Write-Host "Temp cleanup: skipped: $($_.Exception.Message)" }
        }
        "CleanupBridgeVersions" {
            if (-not $BridgeRoot -or -not $KeepVersion) { throw "BridgeRoot and KeepVersion are required." }
            Remove-EngramOldBridgeVersions -BridgeRoot $BridgeRoot -KeepVersion $KeepVersion
        }
        default { throw "Action is required (Sidestep, Restore, Cleanup, CleanupTemp, CleanupBridgeVersions)." }
    }
}
