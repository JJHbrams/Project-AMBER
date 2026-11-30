#Requires -Version 5
<#
.SYNOPSIS
    Proves the onedir MCP bridge is exactly one process per client session.
.DESCRIPTION
    The old onefile bridge was a bootloader plus a python child and unpacked ~50 MB into
    %TEMP%\_MEIxxxx on every launch. The onedir bridge runs Python inside its own process
    and unpacks nothing. Dot-source this file and call Test-BridgeSingleProcess; it returns
    $null when both hold, otherwise the failure reason.
#>

function Test-BridgeSingleProcess([string]$BridgeExe) {
    if (-not (Test-Path -LiteralPath $BridgeExe)) { return "bridge executable missing: $BridgeExe" }
    $tempDir = [IO.Path]::GetTempPath()
    $listMei = {
        @(Get-ChildItem -LiteralPath $tempDir -Filter "_MEI*" -Directory -ErrorAction SilentlyContinue |
            Where-Object { Get-ChildItem -LiteralPath $_.FullName -Filter "mcp-*.dist-info" -Directory -ErrorAction SilentlyContinue } |
            ForEach-Object { $_.FullName })
    }
    $meiBefore = & $listMei
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $BridgeExe
    $psi.Arguments = "--upstream-url http://127.0.0.1:9/mcp --state-url http://127.0.0.1:9/state"
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardInput = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.EnvironmentVariables["ENGRAM_STM_TOKEN"] = "smoke"
    $process = [System.Diagnostics.Process]::Start($psi)
    $reason = $null
    try {
        $maxChildren = 0
        $samples = 0
        $deadline = (Get-Date).AddSeconds(6)
        while ((Get-Date) -lt $deadline -and -not $process.HasExited) {
            # The onefile signature is a bootloader whose child is the same bridge image.
            # Other children are not a second bridge: conhost.exe is the console host of every
            # console program, and Python 3.11's platform module briefly runs `cmd /c ver`.
            $bridgeName = [IO.Path]::GetFileName($BridgeExe)
            $children = @(Get-CimInstance Win32_Process -Filter "ParentProcessId = $($process.Id)" -ErrorAction SilentlyContinue |
                Where-Object { $_.Name -ieq $bridgeName })
            $maxChildren = [Math]::Max($maxChildren, $children.Count)
            $samples++
            Start-Sleep -Milliseconds 500
        }
        if ($samples -eq 0) {
            $reason = "bridge exited before the child-process check (exit $($process.ExitCode))"
        } elseif ($maxChildren -gt 0) {
            $reason = "bridge spawned $maxChildren child process(es); expected a single process"
        }
    } finally {
        try { if (-not $process.HasExited) { $process.Kill() } } catch { }
        $null = $process.WaitForExit(5000)
        $process.Dispose()
    }
    if (-not $reason) {
        $meiAfter = & $listMei
        $created = @($meiAfter | Where-Object { $meiBefore -notcontains $_ })
        if ($created.Count -gt 0) { $reason = "bridge unpacked into %TEMP%: $($created[0])" }
    }
    return $reason
}
