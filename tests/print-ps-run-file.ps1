<#
.SYNOPSIS
    Writes a run file with run-scenarios.ps1's own functions, so the host's reader
    (tools/run_results.py) can be held to what the Windows runner writes.

.DESCRIPTION
    Loads the functions of run-scenarios.ps1 (the rest of the script needs a lab guest),
    fills a scenario directory with what a run leaves (an alert snapshot holding one alert
    with a dash, quotes and backslashes, a scenario log with FAIL lines), records it as the
    runner does, and writes the run file to -Out with Write-RunFile. A second scenario has
    no sidecar and no alert. Under strict mode, as in the runner.
    tests/test_run_results.py runs this where pwsh is installed:

        pwsh -File tests/print-ps-run-file.ps1 -Out <run.json>
#>
param(
    [Parameter(Mandatory)][string]$Out
)
Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
$Script = Join-Path (Split-Path -Parent $PSScriptRoot) "runner" "run-scenarios.ps1"

$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Script, [ref]$tokens, [ref]$errors)
if ($errors) { throw "$Script does not parse: $($errors[0])" }
$functions = $ast.EndBlock.Statements | Where-Object { $_ -is [System.Management.Automation.Language.FunctionDefinitionAst] }
. ([scriptblock]::Create(($functions | ForEach-Object { $_.Extent.Text }) -join "`n"))

$work = Join-Path ([System.IO.Path]::GetTempPath()) ("rig-run-file-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $work | Out-Null
try {
    $utf8 = New-Object System.Text.UTF8Encoding $false
    $dash = [string][char]0x2014
    $sidecar = Join-Path $work "encoded-powershell.yaml"
    [System.IO.File]::WriteAllText($sidecar, "expected_detections:`n  - technique: `"T1059.001`"`n    min_count: 1`n", $utf8)
    $snapshot = Join-Path $work "alerts.snapshot.ndjson"
    [System.IO.File]::WriteAllText($snapshot, '{"technique":"T1059.001","message":"C:\\a \"b\" ' + $dash + ' <c>"}' + "`n`n", $utf8)
    $log = Join-Path $work "scenario.log"
    [System.IO.File]::WriteAllText($log, "ok`n   FAIL: no marker`nfine`nERROR x`n", [System.Text.Encoding]::Unicode)

    $row = [pscustomobject]@{ Set = "default"; Expect = "-"; Note = "a note" }
    $ran = New-ScenarioResult -Name "encoded-powershell" -Row $row -Sidecar $sidecar
    $ran.script_exit = 1
    $ran.seconds = 20
    $ran.agent_log = Join-Path $work "agent.log"
    $ran.alerts = @(Read-TextLines $snapshot)
    $ran.script_failures = @(Get-ScenarioFailureLines $log)

    $bare = [pscustomobject]@{ Set = "opt-in"; Expect = "T1197:1:0"; Note = "-" }
    $quiet = New-ScenarioResult -Name "bits-job" -Row $bare -Sidecar (Join-Path $work "bits-job.yaml")
    $quiet.alerts = @(Read-TextLines (Join-Path $work "missing.ndjson"))
    $quiet.script_failures = @(Get-ScenarioFailureLines (Join-Path $work "missing.log"))

    $buildInfo = Join-Path $work "build-info"
    [System.IO.File]::WriteAllText($buildInfo, "agent_bin=C:\a\agent.exe`r`nsource=agent 1a2b`r`nrustc=rustc 1.99.1 (x=y)`r`n", $utf8)
    Write-RunFile -Path $Out -Run ([ordered]@{
        format = 1; report = "2026-11-29-win11"; machine = "win11"; hostname = "DESKTOP"; os = "Windows 11"
        os_build = [ordered]@{ version = "10.0.26200"; arch = "AMD64" }; build = (Read-BuildInfo $buildInfo)
        sources_at_run = "agent 1a2b"; started = "2026-11-29 00:05"; seconds = 119; content = "rules\"
        run_dir = $work; scenarios = @($ran, $quiet)
    })
} finally {
    Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
}
