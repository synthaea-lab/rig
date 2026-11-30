<#
  The lab's scenario runner for Windows guests: the counterpart of run-scenarios.sh, run
  INSIDE the guest after agent-build.ps1 (`python rig.py run <machine>` does both ends).

    powershell -ExecutionPolicy Bypass -File C:\synthaea\rig\runner\run-scenarios.ps1 `
        -Machine win11 [-Source "..."] [-Report <name>] [scenario ...]

  For each selected scenario (default: the `default` set of scenarios-windows.conf): start
  the agent (standalone, or connected to the lab console with -Console) on the rules checkout with a lab config confined to the run
  directory, wait for its first event, run the scenario, let the alerts settle, snapshot
  them, and stop the agent. The runner collects and does not judge: it writes what it saw
  (the script's exit code, the alert snapshot, the scenario's .yaml sidecar or, without one,
  the catalog's `expect` column) to the run file runs\<stamp>\run.json and prints
  `RESULTS: <path>`. The judge on the host (tools/judge.py) gives the verdicts, the same for
  both guests, and writes the report. -Report is the report's name, recorded in the run file,
  which rig.py gives as on Linux; without it, the name is <UTC stamp>-<machine>.

  Needs an elevated session: an administrator's WinRM session already is one, as the
  vagrant user's is. ASCII only, Windows PowerShell 5.1 compatible, strict mode (Latest)
  throughout, LabAgent.ps1 included.
#>
# Named parameters only: the scenario names that follow -Machine and -Source (as rig.py
# passes them) go to $Names, never to $Root or $State by position.
[CmdletBinding(PositionalBinding = $false)]
param(
  [string]$Machine = $env:COMPUTERNAME,
  [string]$Source = "unknown (set by rig.py)",
  [string]$Report = "",
  [string]$Root = "C:\synthaea",
  [string]$State = "C:\synthaea-rig",
  # The lab console the agent uploads to as detections fire (rig.py run --console), and the
  # directory holding its CA and this machine's client certificate and key (ca.crt,
  # client.crt, client.key). Without -Console the agent runs standalone.
  [string]$Console = "",
  [string]$ConsoleCerts = "",
  [Parameter(ValueFromRemainingArguments = $true)][string[]]$Names = @()
)
Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

# The run file's format, which tools/run_results.py checks (RUN_FILE_FORMAT).
$runFileFormat = 1

function Read-TextLines {
  <# The non-empty lines of the text file $File; none when it is missing. The agent writes
     UTF-8, which Windows PowerShell 5.1 reads as ANSI unless told; a byte order mark (the
     UTF-16 of a 5.1 redirection) still wins. Plain .NET strings: the ones Get-Content
     returns carry properties that 5.1's ConvertTo-Json would serialize. #>
  param([Parameter(Mandatory)][string]$File)
  if (Test-Path -LiteralPath $File) {
    [System.IO.File]::ReadAllLines($File, [System.Text.Encoding]::UTF8) | Where-Object { $_ -ne "" }
  }
}

function Read-TextFile {
  <# The whole of the text file $File, or $null when it is missing. #>
  param([Parameter(Mandatory)][string]$File)
  if (Test-Path -LiteralPath $File) { [System.IO.File]::ReadAllText($File, [System.Text.Encoding]::UTF8) } else { $null }
}

function Read-BuildInfo {
  <# The key=value lines of build-info (agent-build.ps1), as an ordered map of strings. #>
  param([Parameter(Mandatory)][string]$File)
  $info = [ordered]@{}
  foreach ($line in Read-TextLines $File) {
    $key, $value = $line -split "=", 2
    $info[$key] = [string]$value
  }
  $info
}

function Get-ScenarioFailureLines {
  <# A scenario that checks its own side says why it failed: the first five FAIL/ERROR
     lines of its log $Log, which the judge shows when the script exited non-zero. #>
  param([Parameter(Mandatory)][string]$Log)
  Read-TextLines $Log | Where-Object { $_ -match '(^|\s)(FAIL|ERROR)' } | Select-Object -First 5 |
    ForEach-Object { $_.TrimStart() }
}

function New-ScenarioResult {
  <# The run file's record of scenario $Name before it runs: its catalog row $Row, and the
     sidecar $Sidecar (null when the scenario has none, and the judge reads the row's
     `expect` instead). The runner fills in what happened. #>
  param(
    [Parameter(Mandatory)][string]$Name,
    [Parameter(Mandatory)]$Row,
    [Parameter(Mandatory)][string]$Sidecar
  )
  [ordered]@{
    name = $Name
    outcome = "ran"
    skip_reason = ""
    agent_log = ""
    script_exit = 0
    seconds = 0
    note = $(if ($Row.Note -eq "-") { "" } else { $Row.Note })
    sidecar = Read-TextFile $Sidecar
    catalog_expect = $Row.Expect
    alerts = @()
    script_failures = @()
  }
}

function Write-RunFile {
  <# Writes the run $Run to $Path as JSON, UTF-8 without a byte order mark. #>
  param(
    [Parameter(Mandatory)]$Run,
    [Parameter(Mandatory)][string]$Path
  )
  $json = ConvertTo-Json -InputObject $Run -Depth 6
  [System.IO.File]::WriteAllText($Path, $json, (New-Object System.Text.UTF8Encoding $false))
}

function Invoke-ScenarioScript {
  <# Runs the scenario $Script in a child Windows PowerShell, every output stream into the
     file $Log, and returns its exit code. A scenario's errors are data, not the runner's:
     Windows PowerShell 5.1 turns each line a native command writes to a redirected stderr
     into an error record, which "Stop" would make terminating. So the preference is
     "Continue" here, in this function's scope only; the caller's stays "Stop". #>
  param(
    [Parameter(Mandatory)][string]$Script,
    [Parameter(Mandatory)][string]$Log
  )
  $ErrorActionPreference = "Continue"
  & powershell -NoProfile -ExecutionPolicy Bypass -File $Script *> $Log
  $LASTEXITCODE
}

function Wait-AlertsQuiet {
  <# Settles: 3 s, then until the alert file $Alerts has been quiet for 2 s (max 20 s). #>
  param([Parameter(Mandatory)][string]$Alerts)
  Start-Sleep -Seconds 3
  $last = -1; $quiet = 0
  for ($i = 0; $i -lt 20 -and $quiet -lt 2; $i++) {
    $size = if (Test-Path $Alerts) { (Get-Item $Alerts).Length } else { 0 }
    if ($size -eq $last) { $quiet++ } else { $quiet = 0 }
    $last = $size; Start-Sleep -Seconds 1
  }
}

# The Windows scenarios live in the scenarios directory's `windows\` platform subfolder
# (the Linux runner reads `linux\`); each scenario's script and sidecar are looked up there.
$scenDir = Join-Path $Root "scenarios\scenarios\windows"
$catalog = Join-Path $PSScriptRoot "scenarios-windows.conf"
. (Join-Path $PSScriptRoot "LabAgent.ps1")
$buildInfo = Join-Path $State "build-info"
if (-not (Test-Path $buildInfo)) { throw "no ${buildInfo}: build first (python rig.py build $Machine)" }
$info = Read-BuildInfo $buildInfo
$agent = $info["agent_bin"]
if (-not (Test-Path $agent)) { throw "agent binary $agent missing: build first" }

$rows = [ordered]@{}
foreach ($line in Get-Content $catalog) {
  if ($line -match '^\s*(#|$)') { continue }
  $c = $line -split '\|' | ForEach-Object { $_.Trim() }
  $rows[$c[0]] = [pscustomobject]@{ Set = $c[1]; Expect = $c[2]; Note = $c[3] }
}

if ($Names.Count -eq 0) { $Names = @($rows.Keys | Where-Object { $rows[$_].Set -eq "default" }) }
foreach ($n in $Names) { if (-not $rows.Contains($n)) { throw "unknown scenario '$n' (see $catalog)" } }
if (Get-Process -Name "agent" -ErrorAction SilentlyContinue) { throw "an agent.exe is already running; stop it first" }

$startedUtc = (Get-Date).ToUniversalTime()
$stamp = $startedUtc.ToString("yyyyMMddTHHmmssZ")
if (-not $Report) { $Report = "$stamp-$Machine" }
$runDir = Join-Path $State "runs\$stamp"
New-Item -ItemType Directory -Force -Path $runDir | Out-Null

# Standalone, or connected to the lab console with this machine's certificate.
$controlPlane = @("--standalone")
if ($Console) {
  if (-not $ConsoleCerts) { throw "-Console needs -ConsoleCerts" }
  $controlPlane = @("--server", $Console, "--ca-cert", "`"$(Join-Path $ConsoleCerts 'ca.crt')`"",
    "--cert", "`"$(Join-Path $ConsoleCerts 'client.crt')`"", "--key", "`"$(Join-Path $ConsoleCerts 'client.key')`"")
}

$results = @()
$t0 = Get-Date
foreach ($n in $Names) {
  Write-Host "== $n"
  $dir = Join-Path $runDir $n
  New-Item -ItemType Directory -Force -Path $dir | Out-Null
  $r = New-ScenarioResult -Name $n -Row $rows[$n] -Sidecar (Join-Path $scenDir "$n.yaml")
  $start = Get-Date
  $config = New-LabAgentConfig -Dir $dir -PipeName "synthaea-lab-runner"
  $labAgent = Start-LabAgent -AgentExe $agent -Config $config -Dir $dir `
    -RunArgs ($controlPlane + @("--content-dir", "`"$Root`"")) -StdoutLog "agent.out.log" -StderrLog "agent.log"
  $r.agent_log = $labAgent.StderrLog
  if (-not (Wait-AgentEvents $labAgent -TimeoutSec 45)) {
    Stop-LabAgent $labAgent
    $r.outcome = "agent-did-not-start"
    $r.seconds = [int]((Get-Date) - $start).TotalSeconds; $results += $r
    Write-Host "   agent did not start (see $($labAgent.StderrLog))"; continue
  }
  Start-Sleep -Seconds 2

  $log = Join-Path $dir "scenario.log"
  $r.script_exit = Invoke-ScenarioScript -Script (Join-Path $scenDir "$n.ps1") -Log $log
  Wait-AlertsQuiet $labAgent.Alerts
  $snap = Join-Path $dir "alerts.snapshot.ndjson"
  if (Test-Path $labAgent.Alerts) { Copy-Item $labAgent.Alerts $snap } else { New-Item -ItemType File $snap | Out-Null }
  # Connected, one more upload tick (5 s) before the stop, so the console has the detections fresh.
  if ($Console) { Start-Sleep -Seconds 6 }
  Stop-LabAgent $labAgent
  $r.seconds = [int]((Get-Date) - $start).TotalSeconds
  $r.alerts = @(Read-TextLines $snap)
  $r.script_failures = @(Get-ScenarioFailureLines $log)
  Write-Host "   script exited $($r.script_exit), $($r.alerts.Count) alert line(s) collected"
  $results += $r
}
$total = [int]((Get-Date) - $t0).TotalSeconds

$os = Get-CimInstance Win32_OperatingSystem
$runFile = Join-Path $runDir "run.json"
Write-RunFile -Path $runFile -Run ([ordered]@{
  format = $runFileFormat
  report = $Report
  machine = $Machine
  hostname = $env:COMPUTERNAME
  os = [string]$os.Caption
  os_build = [ordered]@{ version = [string]$os.Version; arch = [string]$env:PROCESSOR_ARCHITECTURE }
  build = $info
  sources_at_run = $Source
  started = $startedUtc.ToString("yyyy-MM-dd HH:mm")
  seconds = $total
  content = "rules\"
  run_dir = $runDir
  scenarios = $results
})
Write-Host ""
Write-Host "== $($Names.Count) scenario(s) collected in ${total}s"
Write-Host "RESULTS: $runFile"
exit 0
