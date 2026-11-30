<#
.SYNOPSIS
    Engram Overlay — 설치타임 경량 구성기 (frozen/통짜 installer 전용)

    네이티브 setup.exe(Inno Setup)가 frozen 번들을 복사한 뒤 호출한다.
    conda/pip/PyInstaller 없이 config·MCP·환경변수·바로가기만 처리한다(순수 PowerShell).

    모든 옵션은 파라미터로 받아 완전 무인 동작한다.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File configure.ps1 `
        -InstallDir "C:\Program Files\EngramOverlay" `
        -DbDir "D:\intel_engram" -WorkDir "D:\intel_engram" `
        -CliProvider claude-code -EnableAutoStart -LaunchNow
#>
param(
    [Parameter(Mandatory)][string]$InstallDir,
    [string]$DbDir = "",
    [string]$WorkDir = "",
    [ValidateSet("copilot", "antigravity", "gemini", "codex", "claude-code", "claude-code-ollama", "ollama")]
    [string]$CliProvider = "claude-code",
    [string]$OllamaModel = "",
    [string]$IdentityName = "",
    # 'none' 설치 안 함 | 'later' 설치하되 선택은 비움 | 그 외는 renderer id
    [ValidateSet('none','reuse','bolttagu-2d','later')][string]$ExternalOverlayMode = "none",
    [string]$ExternalOverlayComponents = '',
    [string]$ExternalComponentManifestPath = '',
    [ValidateSet("yes", "no")]
    [string]$ExternalOverlaySdk = "no",
    [switch]$EnableAutoStart,
    [ValidateSet('preserve','on','off')][string]$AutoStart = 'preserve',
    [ValidateSet('start','skip')][string]$ExternalOverlay = 'start',
    [switch]$NoStart,
    [switch]$LaunchNow,
    [switch]$Uninstall,
    # setup.exe(Inno) 의 addons 페이지에서 넘어온다. -Addons 는 콤마로 이어붙인
    # 단일 문자열("a,b,c")로 오거나 배열 원소 여러 개로 올 수 있어 둘 다 받는다.
    [string[]]$Addons = @(),
    [string]$AddonPayloadRoot = "",
    # setup.exe 가 onedir 브리지를 {InstallDir}\bridge\<BridgeVersion>\ 에 깔았다.
    [string]$BridgeVersion = ""
)

$ErrorActionPreference = "Stop"
if ($EnableAutoStart) { $AutoStart = 'on' }
if ($NoStart -and $AutoStart -ne 'preserve') { throw '-NoStart requires -AutoStart preserve.' }
. (Join-Path $PSScriptRoot 'joint-startup.ps1')
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()

# One-release non-interactive compatibility only; the GUI and docs expose
# Antigravity exclusively.
if ($CliProvider -eq "gemini") {
    Write-Warn "Deprecated -CliProvider gemini mapped to antigravity."
    $CliProvider = "antigravity"
}

function Write-Step($m) { Write-Host "  [+] $m" -ForegroundColor Cyan }
function Write-Ok($m)   { Write-Host "  [OK] $m" -ForegroundColor Green }
function Write-Warn($m) { Write-Host "  [!] $m" -ForegroundColor Yellow }

# ── 경로 ────────────────────────────────────────────────────
$ShimDir       = Join-Path $env:USERPROFILE ".engram"
$DistExe       = Join-Path $InstallDir "dist\engram-overlay\engram-overlay.exe"
$UserConfig    = Join-Path $ShimDir "user.config.yaml"
$OverlayConfig = Join-Path $ShimDir "overlay.user.yaml"
$CopilotInstructions = Join-Path $ShimDir "copilot-instructions.md"
$CopilotInstructionsSource = Join-Path $InstallDir "config\clients\copilot.md"
$InstallerTemplates = Join-Path $InstallDir "installer\templates"
$WorkflowSkillsSource = Join-Path $InstallDir ".github\skills"
$EnvFile       = Join-Path $ShimDir ".env"
$MCP_HTTP_PORT = 17385
$Utf8NoBom     = [System.Text.UTF8Encoding]::new($false)

# 설치기는 Windows PowerShell 5.1 로 이 스크립트를 돌린다. PS7 셸에서 setup 을 띄우면
# PSModulePath 에 PS7 모듈 경로가 섞여 5.1 이 PS7 전용 모듈(Archive 1.2.x 등)을 로드하고
# .NET Core 전용 API 에서 실패한다(2026-11-25 실측). 5.1 기본 경로만 남긴다.
if ($PSVersionTable.PSEdition -eq 'Desktop' -and $env:PSModulePath) {
    $env:PSModulePath = (($env:PSModulePath -split ';') | Where-Object {
        $_ -and $_ -notmatch '\\PowerShell\\(7[^\\]*\\)?Modules\\?$'
    }) -join ';'
}

if (-not (Test-Path $ShimDir)) { New-Item $ShimDir -ItemType Directory -Force | Out-Null }
$ConfigureLogDir = Join-Path $ShimDir "logs"
if (-not (Test-Path $ConfigureLogDir)) { New-Item $ConfigureLogDir -ItemType Directory -Force | Out-Null }
$ConfigureLog = Join-Path $ConfigureLogDir ("configure-{0}.log" -f (Get-Date -Format "yyyyMMdd-HHmmss-fff"))
Start-Transcript -Path $ConfigureLog -Force | Out-Null
$script:ConfigureTranscriptStarted = $true
Write-Host "  Configure log: $ConfigureLog" -ForegroundColor DarkGray

$ExternalOverlayHelper = Join-Path $PSScriptRoot "external-overlay.ps1"
if (Test-Path -LiteralPath $ExternalOverlayHelper) { . $ExternalOverlayHelper }
$PinnedExternalOverlayVersion = if (Get-Command Get-PinnedExternalOverlayVersion -ErrorAction SilentlyContinue) {
    Get-PinnedExternalOverlayVersion -InstallerDir $PSScriptRoot
} else { "unpinned" }

function Stop-ConfigureTranscriptSafely {
    if (-not $script:ConfigureTranscriptStarted) { return }
    try {
        Stop-Transcript | Out-Null
    } catch {
        # Logging cleanup must never replace the installer's original result.
        try { Write-Host "  [!] Configure log close failed: $_" -ForegroundColor Yellow } catch {}
    } finally {
        $script:ConfigureTranscriptStarted = $false
    }
}

function Exit-Configure([int]$Code) {
    Stop-ConfigureTranscriptSafely
    exit $Code
}

function Invoke-EngramFrozenRole {
    param(
        [Parameter(Mandatory)][string]$Role,
        [Parameter(Mandatory)][string[]]$ArgumentList
    )

    $process = Start-Process `
        -FilePath $DistExe `
        -ArgumentList (@("--role", $Role) + $ArgumentList) `
        -WorkingDirectory (Split-Path $DistExe) `
        -Wait `
        -PassThru `
        -WindowStyle Hidden
    return $process.ExitCode
}

function Remove-EngramManagedClaudeHooks {
    $settingsPath = Join-Path $env:USERPROFILE ".claude\settings.json"
    $markers = @("engram-sessionstart-hook", "engram-claude-pretool-hook")
    $scripts = @(
        (Join-Path $ShimDir "engram-sessionstart-hook.ps1"),
        (Join-Path $ShimDir "engram-claude-pretool-hook.ps1")
    )

    $settingsChanged = $false
    if (Test-Path $settingsPath) {
        try {
            $settings = Get-Content $settingsPath -Raw | ConvertFrom-Json -ErrorAction Stop
        } catch {
            throw "Unable to update Claude hooks in $settingsPath because it could not be parsed as JSON. Repair or remove the file, then retry uninstall. Engram-managed hook scripts were preserved."
        }
        if ($settings -isnot [pscustomobject]) {
            throw "Unable to update Claude hooks in $settingsPath because the top-level JSON value is not an object. Repair the file, then retry uninstall. Engram-managed hook scripts were preserved."
        }
        if ($settings.PSObject.Properties["hooks"] -and $settings.hooks -and $settings.hooks -isnot [pscustomobject]) {
            throw "Unable to update Claude hooks in $settingsPath because 'hooks' is not a JSON object. Repair the file, then retry uninstall. Engram-managed hook scripts were preserved."
        }
        if ($settings -and $settings.PSObject.Properties["hooks"]) {
            foreach ($eventName in @("SessionStart", "PreToolUse")) {
                $entriesRaw = $settings.hooks.$eventName
                if ($null -eq $entriesRaw) { continue }
                $kept = New-Object System.Collections.ArrayList
                foreach ($entry in @($entriesRaw)) {
                    if (-not ($entry -and $entry.PSObject.Properties["hooks"])) {
                        [void]$kept.Add($entry)
                        continue
                    }
                    $originalHooks = @($entry.hooks)
                    $filteredHooks = New-Object System.Collections.ArrayList
                    $removedHooks = $false
                    foreach ($hook in $originalHooks) {
                        $removeHook = $false
                        $command = ""
                        if ($hook -and $hook.PSObject.Properties["command"]) {
                            $command = [string]$hook.command
                        }
                        foreach ($marker in $markers) {
                            if ($command -like "*$marker*") {
                                $removeHook = $true
                                $removedHooks = $true
                                break
                            }
                        }
                        if (-not $removeHook) { [void]$filteredHooks.Add($hook) }
                    }
                    if ($filteredHooks.Count -gt 0) {
                        if ($removedHooks) {
                            $entry.hooks = @($filteredHooks)
                            $settingsChanged = $true
                        }
                        [void]$kept.Add($entry)
                    } elseif ($originalHooks.Count -gt 0) {
                        $settingsChanged = $true
                    }
                }
                if ($kept.Count -gt 0) {
                    $settings.hooks.$eventName = @($kept)
                } else {
                    if ($settings.hooks.PSObject.Properties[$eventName]) {
                        $settings.hooks.PSObject.Properties.Remove($eventName)
                        $settingsChanged = $true
                    }
                }
            }
            if ($settings.hooks.PSObject.Properties.Count -eq 0 -and $settings.PSObject.Properties["hooks"]) {
                $settings.PSObject.Properties.Remove("hooks")
                $settingsChanged = $true
            }
            if ($settingsChanged) {
                try {
                    [System.IO.File]::WriteAllText($settingsPath, (($settings | ConvertTo-Json -Depth 12) + "`n"), $Utf8NoBom)
                } catch {
                    throw "Unable to update Claude hooks in $settingsPath. Check file permissions and retry uninstall. Engram-managed hook scripts were preserved."
                }
                Write-Ok "Removed Engram-managed Claude hooks"
            }
        }
    }

    foreach ($scriptPath in $scripts) {
        if (Test-Path $scriptPath) {
            Remove-Item $scriptPath -Force
            Write-Ok "Removed: $scriptPath"
        }
    }
}

function Remove-EngramManagedCodexHooks {
    $hooksPath = Join-Path $env:USERPROFILE ".codex\hooks.json"
    if (-not (Test-Path $hooksPath)) { return }
    try {
        $settings = Get-Content $hooksPath -Raw | ConvertFrom-Json -ErrorAction Stop
    } catch {
        throw "Unable to update Codex hooks in $hooksPath because it could not be parsed as JSON. Repair or remove the file, then retry uninstall."
    }
    if ($settings -isnot [pscustomobject]) {
        throw "Unable to update Codex hooks in $hooksPath because the top-level JSON value is not an object."
    }
    if (-not ($settings.PSObject.Properties["hooks"] -and $settings.hooks.PSObject.Properties["PreToolUse"])) { return }

    $kept = New-Object System.Collections.ArrayList
    $changed = $false
    foreach ($entry in @($settings.hooks.PreToolUse)) {
        if (-not ($entry -and $entry.PSObject.Properties["hooks"])) {
            [void]$kept.Add($entry)
            continue
        }
        $filtered = New-Object System.Collections.ArrayList
        foreach ($hook in @($entry.hooks)) {
            $command = if ($hook -and $hook.PSObject.Properties["command"]) { [string]$hook.command } else { "" }
            if ($command -like "*engram-codex-pretool-hook*") {
                $changed = $true
            } else {
                [void]$filtered.Add($hook)
            }
        }
        if ($filtered.Count -gt 0) {
            $entry.hooks = @($filtered)
            [void]$kept.Add($entry)
        }
    }
    if (-not $changed) { return }
    if ($kept.Count -gt 0) {
        $settings.hooks.PreToolUse = @($kept)
    } else {
        $settings.hooks.PSObject.Properties.Remove("PreToolUse")
    }
    if ($settings.hooks.PSObject.Properties.Count -eq 0) {
        $settings.PSObject.Properties.Remove("hooks")
    }
    [System.IO.File]::WriteAllText($hooksPath, (($settings | ConvertTo-Json -Depth 12) + "`n"), [System.Text.UTF8Encoding]::new($false))
    Write-Ok "Removed Engram-managed Codex hooks"
}

function Remove-EngramCodexPretoolWrapper {
    # Only our own generated wrapper (its header names the Engram Overlay).
    $wrapper = Join-Path $ShimDir "engram-codex-pretool-hook.ps1"
    if (-not (Test-Path $wrapper)) { return }
    try {
        if ((Get-Content $wrapper -TotalCount 1 -ErrorAction Stop) -like "*engram agent PreToolUse hook wrapper*") {
            Remove-Item $wrapper -Force -ErrorAction Stop
            Write-Ok "Removed Engram Codex policy hook wrapper"
        }
    } catch {
        Write-Warn "Could not remove ${wrapper}: $($_.Exception.Message)"
    }
}

# ── Uninstall / install ─────────────────────────────────────
# The finally block also closes the transcript for unexpected terminating
# errors. Explicit outcomes use Exit-Configure so their original exit code is
# retained even if transcript cleanup itself fails.
try {
if ($Uninstall) {
    Write-Step "Uninstall — 바로가기/환경변수 정리 (DB·config 보존)"
    . (Join-Path $PSScriptRoot 'stop-engram-processes.ps1')
    Stop-EngramArtifactProcesses -ArtifactDir (Split-Path $DistExe) | Out-Null
    Set-EngramJointStartup -Mode off -HostExecutable $DistExe
    Remove-EngramManagedClaudeHooks
    Remove-EngramManagedCodexHooks
    Remove-EngramCodexPretoolWrapper
    $uninstallProgramsFolder = Get-EngramKnownFolder -Name "Programs"
    $uninstallStartupFolder = Get-EngramKnownFolder -Name "Startup"
    $legacyShortcutPaths = [Collections.Generic.List[string]]::new()
    if ($uninstallProgramsFolder) {
        $legacyShortcutPaths.Add((Join-Path $uninstallProgramsFolder "AMBER (ENGRAM).lnk"))
        $legacyShortcutPaths.Add((Join-Path $uninstallProgramsFolder "Engram Overlay.lnk"))
    } else {
        Write-Warn "시작 메뉴(Programs) 폴더 경로를 확인할 수 없어 해당 바로가기 정리를 건너뜁니다."
    }
    if ($uninstallStartupFolder) {
        $legacyShortcutPaths.Add((Join-Path $uninstallStartupFolder "AMBER (ENGRAM).lnk"))
        $legacyShortcutPaths.Add((Join-Path $uninstallStartupFolder "engram-overlay.lnk"))
    } else {
        Write-Warn "시작프로그램(Startup) 폴더 경로를 확인할 수 없어 자동 시작 바로가기 정리를 건너뜁니다."
    }
    foreach ($lnk in $legacyShortcutPaths) { if (Test-Path $lnk) { Remove-Item $lnk -Force; Write-Ok "Removed: $lnk" } }
    foreach ($v in @("ENGRAM_DB_DIR", "ENGRAM_WORKDIR", "ENGRAM_PROJECT_ROOT")) {
        [Environment]::SetEnvironmentVariable($v, $null, "User")
    }
    if ([Environment]::GetEnvironmentVariable("COPILOT_CUSTOM_INSTRUCTIONS_DIRS", "User") -eq $ShimDir) {
        [Environment]::SetEnvironmentVariable("COPILOT_CUSTOM_INSTRUCTIONS_DIRS", $null, "User")
    }
    Write-Ok "Done (DB/config preserved at $ShimDir)"
    Exit-Configure 0
}

if (-not (Test-Path $DistExe)) {
    Write-Warn "engram-overlay.exe 없음: $DistExe — 번들 복사가 선행돼야 합니다."
    Exit-Configure 1
}
if (-not $DbDir)   { $DbDir   = if (Test-Path "D:\") { "D:\intel_engram" } else { "C:\intel_engram" } }
if (-not $WorkDir) { $WorkDir = $DbDir }
if (-not (Test-Path $DbDir)) { New-Item $DbDir -ItemType Directory -Force | Out-Null }

Write-Host ""
Write-Host "  AMBER (ENGRAM) — Configure" -ForegroundColor Magenta
Write-Host "  InstallDir : $InstallDir" -ForegroundColor DarkGray
Write-Host "  DB / Work  : $DbDir / $WorkDir" -ForegroundColor DarkGray
$providerLabel = $CliProvider
if ($OllamaModel) { $providerLabel = "$CliProvider ($OllamaModel)" }
Write-Host "  Provider   : $providerLabel" -ForegroundColor DarkGray
Write-Host ""

# ── 1. DB / Wiki / Directives bootstrap ─────────────────────
$serviceConfig = Get-EngramLaunchContract -Executable $DistExe -Role service-config
$MCP_HTTP_PORT = [int]$serviceConfig.mcp_port
# Keep this before config migration and external CLI/MCP registration.  A
# legacy user may have a valid selected DB/wiki directory but malformed client
# config; managed manuals must still be repaired before those fallible steps.
Write-Step "DB / Wiki / Directives 초기화"
$installBootstrapArgs = @(
    "--db-dir", ('"{0}"' -f $DbDir),
    "--templates-dir", ('"{0}"' -f $InstallerTemplates)
)
$installBootstrapExitCode = Invoke-EngramFrozenRole `
    -Role "install-bootstrap" `
    -ArgumentList $installBootstrapArgs
if ($installBootstrapExitCode -ne 0) {
    Write-Warn "초기화 실패 (exit=$installBootstrapExitCode, log=$ConfigureLog)"
    Exit-Configure 1
}
Write-Ok "DB schema, wiki starter files, directives"

# ── 2. user.config.yaml (템플릿, python 불필요) ──────────────
Write-Step "user.config.yaml"
if (-not (Test-Path $UserConfig)) {
    $u = @"
# User runtime overrides for Engram.
db:
  root_dir: "$($DbDir -replace '\\','/')"

workdir: "$($WorkDir -replace '\\','/')"

# Optional external human-readable daily note folder.
# memory:
#   auto_checkpoint:
#     external_daily_dir: "D:/Notes/daily"

# watch_workspaces:
#   - C:/Users/yourname/Desktop/Workspace
"@
    [System.IO.File]::WriteAllText($UserConfig, $u, $Utf8NoBom)
    Write-Ok "Created: $UserConfig"
} else {
    $installUserConfigArgs = @(
        "--config-path", ('"{0}"' -f $UserConfig),
        "--db-dir", ('"{0}"' -f $DbDir),
        "--workdir", ('"{0}"' -f $WorkDir)
    )
    $installUserConfigExitCode = Invoke-EngramFrozenRole `
        -Role "install-user-config" `
        -ArgumentList $installUserConfigArgs
    if ($installUserConfigExitCode -ne 0) {
        Write-Warn "사용자 설정 경로 갱신 실패 (exit=$installUserConfigExitCode)"
        Exit-Configure 1
    }
    Write-Ok "Updated: $UserConfig (db.root_dir, workdir)"
}

# ── 3. overlay.user.yaml (provider/모델/mcp 포트) ────────────
Write-Step "overlay.user.yaml"
$ollamaLine = if ($OllamaModel) { "  ollama_model: `"$OllamaModel`"`n" } else { "" }
$o = @"
cli:
  provider: "$CliProvider"
$ollamaLine
mcp:
  http_port: $MCP_HTTP_PORT
"@
if (-not (Test-Path $OverlayConfig)) {
    [System.IO.File]::WriteAllText($OverlayConfig, $o, $Utf8NoBom)
    Write-Ok "Created: $OverlayConfig"
} else {
    $overlayConfigArgs = @("--config-path", ('"{0}"' -f $OverlayConfig), "--overlay-provider", $CliProvider, "--overlay-mcp-port", $MCP_HTTP_PORT)
    if ($OllamaModel) { $overlayConfigArgs += @("--overlay-ollama-model", $OllamaModel) }
    $overlayConfigExitCode = Invoke-EngramFrozenRole -Role "install-user-config" -ArgumentList $overlayConfigArgs
    if ($overlayConfigExitCode -ne 0) { Write-Warn "overlay.user.yaml provider 갱신 실패 (exit=$overlayConfigExitCode)"; Exit-Configure 1 }
    Write-Ok "Updated: $OverlayConfig (cli.provider, mcp.http_port)"
}

# ── 4. MCP 설정 (JSON, PowerShell 네이티브) ──────────────────
# 모든 클라이언트가 overlay 수명 공유 HTTP 서버(127.0.0.1:$MCP_HTTP_PORT)로 접속.
Write-Step "MCP 설정 (HTTP)"
$mcpUrl = "http://127.0.0.1:$MCP_HTTP_PORT/mcp"

function Merge-JsonMcp {
    param([string]$Path, [string]$ServersKey, [hashtable]$Entry)
    try {
        $dir = Split-Path $Path
        if ($dir -and -not (Test-Path $dir)) { New-Item $dir -ItemType Directory -Force | Out-Null }
        $root = if (Test-Path $Path) {
            try { Get-Content $Path -Raw | ConvertFrom-Json } catch { [PSCustomObject]@{} }
        } else { [PSCustomObject]@{} }
        if (-not $root.PSObject.Properties[$ServersKey]) {
            $root | Add-Member -NotePropertyName $ServersKey -NotePropertyValue ([PSCustomObject]@{}) -Force
        }
        foreach ($legacy in @("continuum")) {
            if ($root.$ServersKey.PSObject.Properties[$legacy]) { $root.$ServersKey.PSObject.Properties.Remove($legacy) }
        }
        if ($root.$ServersKey.PSObject.Properties["engram"]) { $root.$ServersKey.PSObject.Properties.Remove("engram") }
        $root.$ServersKey | Add-Member -NotePropertyName engram -NotePropertyValue ([PSCustomObject]$Entry) -Force
        [System.IO.File]::WriteAllText($Path, ($root | ConvertTo-Json -Depth 12), $Utf8NoBom)
        return $true
    } catch {
        Write-Warn "MCP 설정 실패 ($Path): $_"
        return $false
    }
}

$httpEntry = @{ type = "http"; url = $mcpUrl }
# Copilot CLI (~/.copilot/mcp-config.json) : mcpServers
if (Merge-JsonMcp -Path (Join-Path $env:USERPROFILE ".copilot\mcp-config.json") -ServersKey "mcpServers" -Entry $httpEntry) { Write-Ok "Copilot CLI" }
# Claude Code (~/.claude.json) : mcpServers
# Claude registration is performed by the preserving bridge adapter below.
# ~/.engram/claude-mcp.json
Write-Step "Claude session lifecycle hooks (compatible CLI only)"
$claudeHooks = Get-EngramLaunchContract -Executable $DistExe -Role claude-monitor-hooks
Write-Host ("  Claude hooks: applied={0}, changed={1}, count={2}, reason={3}" -f $claudeHooks.applied, $claudeHooks.changed, $claudeHooks.hook_count, $claudeHooks.reason)
# Codex's root/config must exist before the hook writer scans it.  This is
# deliberately separate from trust: provisioning definitions never approves
# their native hashes.
$codexRoot = Join-Path $env:USERPROFILE ".codex"
if (-not (Test-Path $codexRoot)) { New-Item -ItemType Directory -Path $codexRoot -Force | Out-Null }
$codexConfig = Join-Path $codexRoot "config.toml"
if (-not (Test-Path $codexConfig)) { [System.IO.File]::WriteAllText($codexConfig, "", $Utf8NoBom) }
Write-Step "Codex session lifecycle hooks (review required; trust is never automatic)"
$codexHooks = Get-EngramLaunchContract -Executable $DistExe -Role codex-monitor-hooks
Write-Host ("  Codex hooks: applied={0}, changed={1}, roots={2}, review_required={3}" -f $codexHooks.applied, $codexHooks.changed, $codexHooks.root_count, $codexHooks.trust_required)
if ($codexHooks.trust_required) { Write-Warn 'Codex: review the changed hooks with /hooks in each affected CLI/Orca configuration. Trust is not automatically granted.' }
foreach ($codexRoot in @($codexHooks.roots)) {
    Write-Host ("  Codex root: {0}; status={1}; reason={2}" -f $codexRoot.root, $codexRoot.status, $codexRoot.reason)
    if ($codexRoot.status -ne 'ready') { Write-Warn $codexRoot.review_instruction }
}
if ($codexHooks.title_policy_review_required) { Write-Warn $codexHooks.title_policy_notice }
# The overlay rewrites the Codex PreToolUse policy hook on start; its command
# (and so Codex's trust hash) changes once on upgrade. Trust is never written.
$codexPolicyHooksFile = Join-Path $env:USERPROFILE ".codex\hooks.json"
if ((Test-Path $codexPolicyHooksFile) -and ((Get-Content $codexPolicyHooksFile -Raw) -match 'engram-codex-pretool-hook')) {
    Write-Warn 'Codex: the engram policy hook (PreToolUse) is updated when the overlay starts. Open Codex and run /hooks to re-approve it; until then Codex policy guidance stays off.'
}

# The bridge adapter also owns ~/.engram/claude-mcp.json.
# VSCode global (%APPDATA%/Code/User/mcp.json) : servers
if (Merge-JsonMcp -Path (Join-Path $env:APPDATA "Code\User\mcp.json") -ServersKey "servers" -Entry $httpEntry) { Write-Ok "VSCode (global)" }
# Antigravity CLI (official AGY user MCP command)
if (Get-Command agy -ErrorAction SilentlyContinue) {
    & agy mcp add engram $mcpUrl *> $null
    if ($LASTEXITCODE -eq 0) { Write-Ok "Antigravity (agy)" } else { Write-Warn "Antigravity MCP 등록 실패 (수동: agy mcp add engram $mcpUrl)" }
}
# Stable server key preserves native MCP hook references for both providers.
Write-Step "MCP recovery bridge (Claude and Codex)"
# onedir 브리지는 버전별 폴더({InstallDir}\bridge\<version>\)에 있다. 설치마다 경로가 바뀌므로
# 등록은 항상 이 설치의 폴더를 가리키게 다시 쓴다. 폴더가 없으면(개발 dist) 산출물 안의 bridge\ 를 쓴다.
$BridgeExe = $null
$BridgeCandidates = @()
if ($BridgeVersion) { $BridgeCandidates += (Join-Path $InstallDir "bridge\$BridgeVersion\engram-mcp-bridge.exe") }
$BridgeCandidates += (Join-Path (Split-Path $DistExe) 'bridge\engram-mcp-bridge.exe')
foreach ($BridgeCandidate in $BridgeCandidates) {
    if (Test-Path -LiteralPath $BridgeCandidate -PathType Leaf) { $BridgeExe = $BridgeCandidate; break }
}
if (-not $BridgeExe) { Write-Warn 'MCP bridge executable missing'; Exit-Configure 1 }
$BridgeDiscovery = Join-Path $env:USERPROFILE '.engram/overlay-state-api-v1.json'
$BridgeCommonArgs = @(
    "--arg=--upstream-url", "--arg=$mcpUrl",
    "--arg=--state-url", "--arg=http://127.0.0.1:17384/state/mcp/events",
    "--arg=--discovery-file", "--arg=$BridgeDiscovery"
)
& $BridgeExe --install --auto-home --command $BridgeExe @BridgeCommonArgs
if ($LASTEXITCODE -ne 0) { Write-Warn 'MCP bridge registration failed'; Exit-Configure 1 }

# 사용자가 opt-in 한 추가 Claude 설정 파일(예: 개발 체크아웃의 .mcp.json)도 같은 브리지로 갱신한다.
# ~/.engram/bridge-extra-configs.json : 설정 파일 경로의 JSON 배열. 없는 파일은 만들지 않는다.
$BridgeExtraList = Join-Path $ShimDir 'bridge-extra-configs.json'
if (Test-Path -LiteralPath $BridgeExtraList -PathType Leaf) {
    try {
        $extraPaths = @(Get-Content -LiteralPath $BridgeExtraList -Raw -Encoding UTF8 | ConvertFrom-Json) |
            ForEach-Object { $_ } | Where-Object { $_ -is [string] -and $_.Trim() } | Select-Object -Unique
    } catch {
        Write-Warn "bridge-extra-configs.json 을 읽지 못해 건너뜁니다: $($_.Exception.Message)"
        $extraPaths = @()
    }
    foreach ($extraPath in @($extraPaths)) {
        if (-not (Test-Path -LiteralPath $extraPath -PathType Leaf)) {
            Write-Warn "추가 브리지 설정 파일이 없어 건너뜁니다: $extraPath"
            continue
        }
        & $BridgeExe --install --claude-config $extraPath --command $BridgeExe @BridgeCommonArgs
        if ($LASTEXITCODE -eq 0) { Write-Ok "추가 브리지 설정 갱신: $extraPath" }
        else { Write-Warn "추가 브리지 설정 갱신 실패(설치는 계속): $extraPath" }
    }
}

# ── 5. .env 템플릿 ───────────────────────────────────────────
if (-not (Test-Path $EnvFile)) {
    [System.IO.File]::WriteAllText($EnvFile, "# Engram 환경변수`n# Discord Bot Token (선택)`nDISCORD_BOT_TOKEN=`n", $Utf8NoBom)
    Write-Ok ".env 템플릿 생성"
}

# ── 6. 환경변수 (User 영구) ──────────────────────────────────
Write-Step "환경변수 (User)"
[Environment]::SetEnvironmentVariable("ENGRAM_DB_DIR", $DbDir, "User")
[Environment]::SetEnvironmentVariable("ENGRAM_WORKDIR", $WorkDir, "User")
[Environment]::SetEnvironmentVariable("ENGRAM_PROJECT_ROOT", $InstallDir, "User")
[Environment]::SetEnvironmentVariable("COPILOT_CUSTOM_INSTRUCTIONS_DIRS", $ShimDir, "User")
[Environment]::SetEnvironmentVariable(("CON" + "TINUUM_DB_DIR"), $null, "User")
Write-Ok "ENGRAM_DB_DIR / ENGRAM_WORKDIR / ENGRAM_PROJECT_ROOT / COPILOT_CUSTOM_INSTRUCTIONS_DIRS"

if (Test-Path $CopilotInstructionsSource) {
    Copy-Item $CopilotInstructionsSource $CopilotInstructions -Force
    Write-Ok "Copilot session protocol: $CopilotInstructions"
} else {
    Write-Warn "Copilot session protocol source 없음: $CopilotInstructionsSource"
}

# ── 7. Copilot / Claude skills ──────────────────────────────
Write-Step "Engram workflow skills"
$sharedSkillNames = @("orchestrate", "sage", "engram-new-session", "engram-task-workflow", "engram-wiki-workflow", "engram-close-session")
foreach ($skillName in $sharedSkillNames) {
    $skillSrc = Join-Path $WorkflowSkillsSource "$skillName\SKILL.md"
    if (-not (Test-Path $skillSrc)) {
        Write-Warn "Skill source 없음: $skillSrc"
        continue
    }
    foreach ($skillRoot in @(
        (Join-Path $env:USERPROFILE ".agents\skills"),
        (Join-Path $env:USERPROFILE ".claude\skills"),
            (Join-Path $env:USERPROFILE ".copilot\skills"),
            (Join-Path $env:USERPROFILE ".codex\skills")
    )) {
        $skillDir = Join-Path $skillRoot $skillName
        if (-not (Test-Path $skillDir)) { New-Item $skillDir -ItemType Directory -Force | Out-Null }
        Copy-Item $skillSrc (Join-Path $skillDir "SKILL.md") -Force
        Write-Ok (Join-Path $skillDir "SKILL.md")
    }
}
$codexSkillNames = @("engram-connect", "engram-hook-trust")
foreach ($skillName in $codexSkillNames) {
    $skillSrc = Join-Path $WorkflowSkillsSource $skillName
    $skillDir = Join-Path $env:USERPROFILE ".codex\skills\$skillName"
    if (-not (Test-Path $skillSrc)) { Write-Warn "Skill source 없음: $skillSrc"; continue }
    if (-not (Test-Path $skillDir)) { New-Item $skillDir -ItemType Directory -Force | Out-Null }
    Copy-Item (Join-Path $skillSrc "*") $skillDir -Recurse -Force
    Write-Ok $skillDir
}
$copilotEngramSkill = Join-Path $WorkflowSkillsSource "engram\SKILL.md"
if (Test-Path $copilotEngramSkill) {
    $skillDir = Join-Path $env:USERPROFILE ".copilot\skills\engram"
    if (-not (Test-Path $skillDir)) { New-Item $skillDir -ItemType Directory -Force | Out-Null }
    Copy-Item $copilotEngramSkill (Join-Path $skillDir "SKILL.md") -Force
    Write-Ok (Join-Path $skillDir "SKILL.md")
} else {
    Write-Warn "Skill source 없음: $copilotEngramSkill"
}
Write-Warn "이미 열려 있던 CLI는 새 환경변수와 skill 목록을 다시 읽지 않습니다. 터미널과 CLI 세션을 새로 시작하세요."

# ── 7f. Addon skills (설치 위저드에서 선택한 것만) ───────────────
$AddonList = @($Addons | ForEach-Object { $_ -split ',' } | ForEach-Object { $_.Trim() } | Where-Object { $_ })
if ($AddonList.Count -eq 0) {
    Write-Host "  Addon 선택 없음 (건너뜀)" -ForegroundColor DarkGray
} else {
    $AddonsHelper = Join-Path $PSScriptRoot "addons.ps1"
    if (-not $AddonPayloadRoot) {
        Write-Warn "Addon 이 선택됐지만 -AddonPayloadRoot 가 없어 설치를 건너뜁니다: $($AddonList -join ', ')"
    } elseif (-not (Test-Path -LiteralPath $AddonsHelper)) {
        Write-Warn "addons.ps1 을 찾을 수 없어 addon 설치를 건너뜁니다: $AddonsHelper"
    } else {
        Write-Step "Addon skills: $($AddonList -join ', ')"
        . $AddonsHelper
        try {
            Install-EngramAddons -PayloadRoot $AddonPayloadRoot -Addons $AddonList -UserProfile $env:USERPROFILE |
                ForEach-Object { Write-Ok $_ }
            Register-EngramAddonMcp -PayloadRoot $AddonPayloadRoot -Addons $AddonList -UserProfile $env:USERPROFILE |
                ForEach-Object { Write-Ok $_ }
        } catch {
            Write-Warn "Addon 설치 실패: $($_.Exception.Message)"
            Exit-Configure 1
        }
    }
}

# ── 8. Identity 이름 (선택) — 첫 실행 시 반영되도록 env 로 전달 ──
if ($IdentityName) {
    [Environment]::SetEnvironmentVariable("ENGRAM_INSTALL_NAME", $IdentityName, "User")
    Write-Ok "Identity: $IdentityName (첫 실행 시 적용)"
}

# ── 9. 바로가기 (exe 직접 타깃 → 작업표시줄 고정 가능) ────────
Write-Step "바로가기"
$exeDir = Split-Path $DistExe
$shell = New-Object -ComObject WScript.Shell
function New-Lnk($path, $desc) {
    $s = $shell.CreateShortcut($path)
    $s.TargetPath = $DistExe
    $s.WorkingDirectory = $exeDir
    $s.Description = $desc
    $s.IconLocation = "$DistExe,0"
    $s.Save()
}
$programsFolder = Get-EngramKnownFolder -Name "Programs"
if ($programsFolder) {
    $startMenu = Join-Path $programsFolder "AMBER (ENGRAM).lnk"
    $legacyStartMenu = Join-Path $programsFolder "Engram Overlay.lnk"
    New-Lnk $startMenu "AMBER (ENGRAM)"
    if (Test-Path $legacyStartMenu) { Remove-Item $legacyStartMenu -Force }
    Write-Ok $startMenu
} else {
    Write-Warn "시작 메뉴(Programs) 폴더 경로를 확인할 수 없어 바로가기 생성을 건너뜁니다."
}
$installStartupFolder = Get-EngramKnownFolder -Name "Startup"
if ($installStartupFolder) {
    $startupLnk = Join-Path $installStartupFolder "AMBER (ENGRAM).lnk"
    $legacyStartupLnk = Join-Path $installStartupFolder "engram-overlay.lnk"
} else {
    $startupLnk = $null
    $legacyStartupLnk = $null
}
# Runtime setup and login registration happen after external installation.

# ── 공급자별 subagent 정의 ────────────────────────────────────────
# planner/coder/servant 는 공급자마다 형식과 경로가 다르다(.md / .agent.md / .toml).
# 이 배치는 소스 설치 경로(modules/07_shims.ps1)에만 배선돼 있어서 설치본 사용자는
# 받지 못했다. 진입점이 둘이면 양쪽에 배선해야 한다.
$AgentDefinitionsInstaller = Join-Path $PSScriptRoot "deploy_agent_definitions.ps1"
if (Test-Path -LiteralPath $AgentDefinitionsInstaller) {
    Write-Step "Subagent 정의 (Claude Code / Copilot CLI / Codex)"
    try {
        & $AgentDefinitionsInstaller -ProjectRoot $InstallDir -UserProfile $env:USERPROFILE |
            ForEach-Object { Write-Ok $_ }
    } catch {
        # core 설치를 세우지 않는다. 무엇이 빠졌는지만 말한다.
        Write-Warn "Subagent 정의를 배치하지 못했습니다: $($_.Exception.Message)"
    }
}

# ── 외부 오버레이(캐릭터) ─────────────────────────────────────────
# Explicit external requests are a required setup outcome: failure preserves
# the installed core files but returns failure instead of claiming completion.
Initialize-EngramExternalRuntime -Mode $ExternalOverlayMode -HostExecutable $DistExe -WheelPath (Join-Path $PSScriptRoot 'external-overlay.whl')
if ($ExternalOverlayComponents) {
    Write-Step "External components v$PinnedExternalOverlayVersion"
    if (-not $ExternalComponentManifestPath) {
        . (Join-Path $PSScriptRoot 'external-bundle.ps1')
        $existingComponents = (Get-EngramInstalledComponents).InstalledComponents
        $requestedComponents = @(@($ExternalOverlayComponents.Split(',')) + @($existingComponents) | Where-Object { $_ } | Sort-Object -Unique) -join ','
        $ExternalComponentManifestPath = Resolve-EngramComponentBundle -Components $requestedComponents -Sdk:($ExternalOverlaySdk -eq 'yes')
    }
    Install-EngramExternalComponents -ManifestPath $ExternalComponentManifestPath -Components $ExternalOverlayComponents -UpdateStartup:(-not $NoStart) | Out-Host
}
if (-not $NoStart) {
    Set-EngramJointStartup -Mode $AutoStart -HostExecutable $DistExe -HostOnly:($ExternalOverlayMode -eq 'none')
}
if ($LaunchNow -and -not $NoStart) {
    Invoke-EngramInstalledLaunch -Executable $DistExe -ExternalOverlay $ExternalOverlay -RequireExternal:($ExternalOverlayMode -ne 'none')
}

if ($ExternalOverlaySdk -eq "yes") {
    if (-not $ExternalComponentManifestPath) {
        . (Join-Path $PSScriptRoot 'external-bundle.ps1')
        $ExternalComponentManifestPath = Resolve-EngramComponentBundle -Sdk
    }
    $sdkPath = Install-EngramOverlaySdk -ManifestPath $ExternalComponentManifestPath
    Write-Ok "External overlay SDK: $sdkPath"
}

Write-Host ""
Write-Host "  Configure 완료." -ForegroundColor Green
Write-Host ""
Exit-Configure 0
} finally {
    Stop-ConfigureTranscriptSafely
}
