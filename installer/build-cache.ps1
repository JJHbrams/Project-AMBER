#Requires -Version 5

function Get-EngramSha256([string]$Path) {
    $stream = [IO.File]::OpenRead($Path)
    $hasher = [Security.Cryptography.SHA256]::Create()
    try {
        return ([BitConverter]::ToString($hasher.ComputeHash($stream))).Replace('-', '').ToLowerInvariant()
    } finally { $stream.Dispose(); $hasher.Dispose() }
}

function Get-EngramInstallerInputFiles([string]$Root, [string]$DistDir) {
    $files = [System.Collections.Generic.List[string]]::new()
    foreach ($relative in @(
        "installer\engram-overlay.iss",
        "installer\configure.ps1",
        "installer\stop-engram-processes.ps1",
        "installer\sidestep-engram-bridge.ps1",
        "installer\joint-startup.ps1",
        "installer\external-wheel.ps1",
        "installer\external-overlay.ps1",
        "installer\external-components.ps1",
        "installer\external-components.pin",
        "installer\component-status.ps1",
        "installer\build-components.ps1",
        "installer\external-bundle.ps1",
        "installer\external-overlay.pin",
        "installer\external-overlay.whl",
        "installer\addons.pin",
        "installer\addons.ps1",
        "installer\addons-schema.ps1",
        "installer\build-addons.ps1",
        "installer\build-addons-includes.ps1",
        "config\overlay.yaml",
        "config\config.yaml",
        "config\clients\copilot.md",
        ".github\skills\engram\SKILL.md",
        ".github\skills\orchestrate\SKILL.md",
        ".github\skills\sage\SKILL.md",
        ".github\skills\engram-new-session\SKILL.md",
        ".github\skills\engram-task-workflow\SKILL.md",
        ".github\skills\engram-wiki-workflow\SKILL.md",
        ".github\skills\engram-close-session\SKILL.md"
    )) {
        $path = Join-Path $Root $relative
        if (Test-Path -LiteralPath $path -PathType Leaf) { $files.Add($path) }
    }
    $skillDir = Join-Path $Root ".github\skills"
    if (Test-Path -LiteralPath $skillDir) {
        Get-ChildItem -LiteralPath $skillDir -File -Recurse | ForEach-Object { $files.Add($_.FullName) }
    }
    $templateDir = Join-Path $Root "installer\templates"
    if (Test-Path -LiteralPath $templateDir) {
        Get-ChildItem -LiteralPath $templateDir -File -Recurse |
            ForEach-Object { $files.Add($_.FullName) }
    }
    $componentDir = Join-Path $Root 'installer\external-components'
    if (Test-Path -LiteralPath $componentDir) {
        Get-ChildItem -LiteralPath $componentDir -File -Recurse | ForEach-Object { $files.Add($_.FullName) }
    }
    $addonsDir = Join-Path $Root 'installer\addons'
    if (Test-Path -LiteralPath $addonsDir) {
        # addons.json 은 매번 조달 시각(generated_at)이 바뀌어 항상 캐시를 깨므로
        # 서명에서 뺀다. 실제 패키징 입력은 zip(추출된 addon 내용)과
        # tree.iss/files.iss/code.iss(선택된 addon 구성) 이며 둘 다 여기 잡힌다.
        Get-ChildItem -LiteralPath $addonsDir -File -Recurse -Exclude 'addons.json' |
            ForEach-Object { $files.Add($_.FullName) }
    }
    $buildManifest = Join-Path $DistDir "build-manifest.json"
    if (Test-Path -LiteralPath $buildManifest -PathType Leaf) {
        $files.Add($buildManifest)
    }
    return @($files | Sort-Object -Unique)
}

function Get-EngramInstallerSignature(
    [string]$Root,
    [string]$DistDir,
    [string]$BuildProfile
) {
    $rootPath = [IO.Path]::GetFullPath($Root).TrimEnd('\')
    $entries = [System.Collections.Generic.List[string]]::new()
    $entries.Add("profile=$BuildProfile")
    foreach ($path in Get-EngramInstallerInputFiles $Root $DistDir) {
        $fullPath = [IO.Path]::GetFullPath($path)
        $relative = if ($fullPath.StartsWith($rootPath, [StringComparison]::OrdinalIgnoreCase)) {
            $fullPath.Substring($rootPath.Length).TrimStart('\').Replace('\', '/')
        } else {
            "dist/build-manifest.json"
        }
        $entries.Add("$relative=$(Get-EngramSha256 $fullPath)")
    }
    $payload = [Text.Encoding]::UTF8.GetBytes(($entries -join "`n"))
    $hasher = [Security.Cryptography.SHA256]::Create()
    try {
        return ([BitConverter]::ToString($hasher.ComputeHash($payload))).Replace("-", "").ToLowerInvariant()
    } finally {
        $hasher.Dispose()
    }
}

function Test-EngramInstallerCache(
    [string]$Root,
    [string]$DistDir,
    [string]$BuildProfile,
    [string]$InstallerPath,
    [string]$CachePath
) {
    if (-not (Test-Path -LiteralPath $InstallerPath -PathType Leaf) -or
        -not (Test-Path -LiteralPath $CachePath -PathType Leaf)) {
        return $false
    }
    try {
        $cache = Get-Content -LiteralPath $CachePath -Raw | ConvertFrom-Json
        $signature = Get-EngramInstallerSignature $Root $DistDir $BuildProfile
        $installer = Get-Item -LiteralPath $InstallerPath
        return (
            $cache.schema_version -eq 1 -and
            $cache.input_signature -eq $signature -and
            [int64]$cache.output_length -eq $installer.Length -and
            $cache.output_sha256 -eq (Get-EngramSha256 $InstallerPath)
        )
    } catch {
        return $false
    }
}

function Write-EngramInstallerCache(
    [string]$Root,
    [string]$DistDir,
    [string]$BuildProfile,
    [string]$InstallerPath,
    [string]$CachePath
) {
    $installer = Get-Item -LiteralPath $InstallerPath
    $cacheDir = Split-Path -Parent $CachePath
    if (-not (Test-Path -LiteralPath $cacheDir)) {
        New-Item -ItemType Directory -Path $cacheDir -Force | Out-Null
    }
    [ordered]@{
        schema_version = 1
        build_profile = $BuildProfile
        input_signature = Get-EngramInstallerSignature $Root $DistDir $BuildProfile
        output_length = [int64]$installer.Length
        output_sha256 = Get-EngramSha256 $InstallerPath
    } | ConvertTo-Json | Set-Content -LiteralPath $CachePath -Encoding UTF8
}
