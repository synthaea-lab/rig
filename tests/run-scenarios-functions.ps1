<#
.SYNOPSIS
    Checks the parts of runner/run-scenarios.ps1 that run without a lab guest.

.DESCRIPTION
    Its functions, defined without running the top level and called under strict mode and
    "Stop" as the runner calls them (tests/strict-mode.ps1 checks that it sets the mode
    first), must read what a scenario left (alert lines in UTF-8, the FAIL/ERROR lines of a
    UTF-16 log, nothing for a missing file), record a scenario for the run file, and run a
    scenario whose errors are data: the exit code comes back, its error records land in the
    log, and the caller's preference stays "Stop". They do not judge: tools/judge.py does,
    and tests/test_run_results.py reads back a run file these functions write. This works
    under pwsh on any OS.
    `python rig.py check` runs this.
#>
param(
    [string]$Script = (Join-Path (Split-Path -Parent $PSScriptRoot) "runner/run-scenarios.ps1")
)
Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Script, [ref]$tokens, [ref]$errors)
if ($errors) { throw "$Script does not parse: $($errors[0])" }

$failures = @()
function Assert-True([bool]$Ok, [string]$What) {
    if (-not $Ok) { $script:failures += $What }
}

# -- Functions ---------------------------------------------------------------------------
$functions = $ast.EndBlock.Statements | Where-Object { $_ -is [System.Management.Automation.Language.FunctionDefinitionAst] }
. ([scriptblock]::Create(($functions | ForEach-Object { $_.Extent.Text }) -join "`n"))

$work = Join-Path ([System.IO.Path]::GetTempPath()) ("rig-run-scenarios-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $work | Out-Null
try {
    # Read-TextLines
    $dash = [string][char]0x2014
    $utf8 = Join-Path $work "alerts.utf8.ndjson"
    [System.IO.File]::WriteAllText($utf8, '{"technique":"T1059","message":"' + $dash + '"}' + "`n`n" + '{"technique":"T1486"}', (New-Object System.Text.UTF8Encoding $false))
    $lines = @(Read-TextLines $utf8)
    Assert-True ($lines.Count -eq 2 -and $lines[0] -ceq ('{"technique":"T1059","message":"' + $dash + '"}')) "Read-TextLines: $($lines -join ' / ')"
    $lines = @(Read-TextLines (Join-Path $work "missing.ndjson"))
    Assert-True ($lines.Count -eq 0) "Read-TextLines of a missing file: $($lines.Count) lines"

    # Read-TextFile
    Assert-True ($null -eq (Read-TextFile (Join-Path $work "missing.yaml"))) "Read-TextFile of a missing file is not null"

    # Get-ScenarioFailureLines, from a log written as a Windows PowerShell 5.1 redirection writes it (UTF-16)
    $log = Join-Path $work "failing.log"
    $logLines = @("start", "  FAIL: one", "error: two", "PREFAILED is not a word match") + (1..5 | ForEach-Object { "ERROR $_" })
    [System.IO.File]::WriteAllLines($log, [string[]]$logLines, [System.Text.Encoding]::Unicode)
    $failureLines = @(Get-ScenarioFailureLines $log)
    Assert-True (($failureLines -join "|") -ceq "FAIL: one|error: two|ERROR 1|ERROR 2|ERROR 3") "Get-ScenarioFailureLines: $($failureLines -join ' | ')"

    # Read-BuildInfo
    $buildInfo = Join-Path $work "build-info"
    Set-Content -LiteralPath $buildInfo -Encoding Ascii -Value @("agent_bin=C:\a\agent.exe", "rustc=rustc 1.99 (x=y)", "bare")
    $info = Read-BuildInfo $buildInfo
    Assert-True ($info["agent_bin"] -ceq "C:\a\agent.exe" -and $info["rustc"] -ceq "rustc 1.99 (x=y)" -and $info["bare"] -ceq "") "Read-BuildInfo: $(($info.GetEnumerator() | ForEach-Object { "$($_.Key)=$($_.Value)" }) -join ', ')"

    # New-ScenarioResult: a catalog note "-" is no note, and a missing sidecar is null
    $result = New-ScenarioResult -Name "bits-job" -Row ([pscustomobject]@{ Set = "opt-in"; Expect = "T1197:1:0"; Note = "-" }) -Sidecar (Join-Path $work "bits-job.yaml")
    Assert-True ($result.outcome -eq "ran" -and $result.note -eq "" -and $null -eq $result.sidecar -and $result.catalog_expect -eq "T1197:1:0") "New-ScenarioResult: $($result | ConvertTo-Json -Compress)"

    # Invoke-ScenarioScript, with a fake `powershell` that behaves as Windows PowerShell 5.1
    # does with a scenario writing to stderr: an error record, then a non-zero exit code.
    $fakeCalls = New-Object System.Collections.ArrayList
    function powershell {
        [void]$fakeCalls.Add($args -join " ")
        Write-Output "scenario stdout"
        Write-Error "scenario stderr"
        $global:LASTEXITCODE = 3
    }
    $log = Join-Path $work "scenario.log"
    $rc = Invoke-ScenarioScript -Script "C:\s\encoded-powershell.ps1" -Log $log
    Assert-True ($rc -eq 3) "Invoke-ScenarioScript returned $rc, not the script's exit code 3"
    Assert-True (($fakeCalls -join "|") -ceq "-NoProfile -ExecutionPolicy Bypass -File C:\s\encoded-powershell.ps1") "Invoke-ScenarioScript ran: $($fakeCalls -join ' | ')"
    $logText = Get-Content -LiteralPath $log -Raw
    Assert-True ($logText -match "scenario stdout" -and $logText -match "scenario stderr") "the scenario's output and errors are not all in its log: $logText"
    Assert-True ($ErrorActionPreference -eq "Stop") "Invoke-ScenarioScript left the caller's preference at $ErrorActionPreference"
} finally {
    Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
}

if ($failures) { throw "runner/run-scenarios.ps1:`n  " + ($failures -join "`n  ") }
Write-Output "runner/run-scenarios.ps1: reads what a scenario left, records it, and runs a scenario whose errors are data"
