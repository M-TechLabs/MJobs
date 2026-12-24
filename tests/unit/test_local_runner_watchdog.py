"""Headless timing tests for ops/local-runners/watchdog.ps1 with a mocked gh CLI.

These tests never run the live watchdog loop and never touch the deployed copy at
H:\\DEV\\mjobs-zoomies-observability\\watchdog.ps1. Each case drives the real
Invoke-WatchdogIteration function from the script against an in-memory fake gh and
a virtual clock, so the 20-second large-pool cadence and the unchanged 60-second /
3-minute / 30-minute timings are checked deterministically.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "ops" / "local-runners" / "watchdog.ps1"
POWERSHELL = shutil.which("pwsh") or shutil.which("powershell")
BASE = 1_700_000_000

PREAMBLE = r'''
$ErrorActionPreference = 'Stop'
$global:LASTEXITCODE = 0
$script:MockNow = 0L
$script:MockVars = @{}
$script:MockRunners = @()
$script:MockStaleRuns = @()
$script:MockWaitingTime = 0L
$script:MockWorkflowCalls = New-Object System.Collections.ArrayList
$script:MockCalls = New-Object System.Collections.ArrayList

function gh {
    $Argv = @($args)
    [void]$script:MockCalls.Add(($Argv -join ' '))
    if ($Argv.Count -ge 2 -and $Argv[0] -eq 'api' -and ($Argv -join ' ') -like '*orgs/M-TechLabs/actions/runners*') {
        $global:LASTEXITCODE = 0
        $script:MockRunners
        return
    }
    if ($Argv.Count -ge 3 -and $Argv[0] -eq 'variable' -and $Argv[1] -eq 'get') {
        $global:LASTEXITCODE = 0
        if ($script:MockVars.ContainsKey($Argv[2])) { "$($script:MockVars[$Argv[2]])" } else { '0' }
        return
    }
    if ($Argv.Count -ge 7 -and $Argv[0] -eq 'variable' -and $Argv[1] -eq 'set') {
        $script:MockVars[$Argv[2]] = [long]$Argv[6]
        $global:LASTEXITCODE = 0
        return
    }
    if ($Argv.Count -ge 2 -and $Argv[0] -eq 'api' -and ($Argv -join ' ') -like '*actions/workflows/*') {
        [void]$script:MockWorkflowCalls.Add([long]$script:MockNow)
        $global:LASTEXITCODE = 0
        $script:MockStaleRuns
        return
    }
    if ($Argv.Count -ge 2 -and $Argv[0] -eq 'api' -and ($Argv -join ' ') -like '*actions/runs/*/jobs*') {
        $global:LASTEXITCODE = 0
        "$($script:MockWaitingTime)"
        return
    }
    if ($Argv.Count -ge 2 -and $Argv[0] -eq 'run' -and $Argv[1] -eq 'view') {
        $global:LASTEXITCODE = 0
        'completed'
        return
    }
    if ($Argv.Count -ge 2 -and $Argv[0] -eq 'run' -and $Argv[1] -eq 'rerun') {
        $global:LASTEXITCODE = 0
        ''
        return
    }
    throw "unexpected gh call: $($Argv -join ' ')"
}

function Invoke-At([long]$seconds) {
    $script:MockNow = $script:Base + $seconds
    Invoke-WatchdogIteration -Pools $Pools -Now ([DateTimeOffset]::FromUnixTimeSeconds($script:MockNow))
}
function RunnerLine([string]$label, [bool]$busy) {
    "$label,linux,x64 $($busy.ToString().ToLower())"
}
function Get-Heartbeat([string]$name) { [long]$script:MockVars[$name] }
function OfflineVars {
    $script:MockVars = @{
        MJOBS_LOCAL_UNTIL = [long]($script:Base + 900)
        MJOBS_LOCAL_DOCKER_UNTIL = [long]($script:Base + 900)
    }
}
function HealthyRunners {
    $script:MockRunners = @(
        (RunnerLine 'mtl-local' $false), (RunnerLine 'mtl-local' $false),
        (RunnerLine 'mtl-local-large' $false), (RunnerLine 'mtl-local-large' $false),
        (RunnerLine 'mtl-local-large' $false)
    )
}
. $env:WD_SCRIPT
'''


def run_driver(tmp_path: Path, body: str) -> dict:
    driver = tmp_path / "driver.ps1"
    out = tmp_path / "out.json"
    text = (
        PREAMBLE
        + "\n$script:Base = 1700000000L\n"
        + textwrap.dedent(body)
        + f"\n$result | ConvertTo-Json -Depth 10 | Set-Content -LiteralPath '{out}'\n"
    )
    driver.write_text(text, encoding="utf-8")
    env = os.environ.copy()
    env["WD_SCRIPT"] = str(SCRIPT)
    proc = subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-File", str(driver)],
        capture_output=True, text=True, timeout=120, env=env,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    return json.loads(out.read_text(encoding="utf-8-sig"))


pytestmark = pytest.mark.skipif(not POWERSHELL, reason="PowerShell is unavailable")


def test_script_has_no_top_level_live_loop_on_dot_source():
    text = SCRIPT.read_text(encoding="utf-8")
    assert "$MyInvocation.InvocationName -ne '.'" in text
    assert "Start-Sleep -Seconds $LoopSeconds" in text
    assert "$LoopSeconds" in text


def test_timing_configuration_is_targeted(tmp_path):
    result = run_driver(tmp_path, r'''
    $byLabel = @{}
    foreach ($p in $Pools) { $byLabel[$p.Label] = $p }
    $result = [ordered]@{
        loop = [int]$LoopSeconds
        lifetime = [int]$Lifetime
        refresh = [int]$Refresh
        backlog = [int]$BacklogCheckMinutes
        hold = [int]$HoldMinutes
        lightCheck = [int]$byLabel['mtl-local'].CheckSeconds
        lightIdle = [int]$byLabel['mtl-local'].IdleChecksRequired
        lightMiss = [int]$byLabel['mtl-local'].MissCheckSeconds
        lightNeedsAll = [bool]$byLabel['mtl-local'].NeedsAll
        largeCheck = [int]$byLabel['mtl-local-large'].CheckSeconds
        largeIdle = [int]$byLabel['mtl-local-large'].IdleChecksRequired
        largeMiss = [int]$byLabel['mtl-local-large'].MissCheckSeconds
        largeNeedsAll = [bool]$byLabel['mtl-local-large'].NeedsAll
        largeRequiredOnline = [int]$byLabel['mtl-local-large'].RequiredOnline
    }
    ''')
    assert result["loop"] == 20
    assert result["lifetime"] == 900
    assert result["refresh"] == 600
    assert result["backlog"] == 3
    assert result["hold"] == 30
    assert result["lightCheck"] == 60
    assert result["lightIdle"] == 3
    assert result["lightMiss"] == 60
    assert result["lightNeedsAll"] is False
    assert result["largeCheck"] == 20
    assert result["largeIdle"] == 1
    assert result["largeMiss"] == 60
    assert result["largeNeedsAll"] is True
    assert result["largeRequiredOnline"] == 3


def test_large_pool_returns_on_first_free_check_20s_later(tmp_path):
    result = run_driver(tmp_path, r'''
    OfflineVars
    $script:MockRunners = @(
        (RunnerLine 'mtl-local' $false), (RunnerLine 'mtl-local' $false),
        (RunnerLine 'mtl-local-large' $true), (RunnerLine 'mtl-local-large' $true),
        (RunnerLine 'mtl-local-large' $true)
    )
    Invoke-At 0
    $large = $Pools | Where-Object { $_.Label -eq 'mtl-local-large' }
    $afterFull = Get-Heartbeat 'MJOBS_LOCAL_DOCKER_UNTIL'
    $busyAfterFull = [bool]$large.Busy
    HealthyRunners
    Invoke-At 10
    $at10 = Get-Heartbeat 'MJOBS_LOCAL_DOCKER_UNTIL'
    Invoke-At 20
    $at20 = Get-Heartbeat 'MJOBS_LOCAL_DOCKER_UNTIL'
    $result = [ordered]@{
        afterFull = $afterFull
        busyAfterFull = $busyAfterFull
        at10 = $at10
        at20 = $at20
        expected = [long]($script:Base + 20 + 900)
        busyAfterFree = [bool]$large.Busy
        idleChecks = [int]$large.IdleChecks
        nextCheckOffset = [long]($large.NextCheck.ToUnixTimeSeconds() - $script:Base)
    }
    ''')
    assert result["afterFull"] == 0
    assert result["busyAfterFull"] is True
    # The large pool is not checked again at 10s, then returns after one 20s free check.
    assert result["at10"] == 0
    assert result["at20"] == result["expected"]
    assert result["busyAfterFree"] is False
    assert result["idleChecks"] == 1
    assert result["nextCheckOffset"] == 40


def test_large_pool_requires_all_three_online_and_idle(tmp_path):
    result = run_driver(tmp_path, r'''
    OfflineVars
    $script:MockRunners = @(
        (RunnerLine 'mtl-local' $false), (RunnerLine 'mtl-local' $false),
        (RunnerLine 'mtl-local-large' $false), (RunnerLine 'mtl-local-large' $false)
    )
    Invoke-At 0
    $large = $Pools | Where-Object { $_.Label -eq 'mtl-local-large' }
    $missingVar = Get-Heartbeat 'MJOBS_LOCAL_DOCKER_UNTIL'
    $missingBusy = [bool]$large.Busy
    $script:MockRunners = @(
        (RunnerLine 'mtl-local' $false), (RunnerLine 'mtl-local' $false),
        (RunnerLine 'mtl-local-large' $true), (RunnerLine 'mtl-local-large' $false),
        (RunnerLine 'mtl-local-large' $false)
    )
    Invoke-At 20
    $stillBusyVar = Get-Heartbeat 'MJOBS_LOCAL_DOCKER_UNTIL'
    $stillBusy = [bool]$large.Busy
    HealthyRunners
    Invoke-At 40
    $result = [ordered]@{
        missingVar = $missingVar
        missingBusy = $missingBusy
        stillBusyVar = $stillBusyVar
        stillBusy = $stillBusy
        restored = Get-Heartbeat 'MJOBS_LOCAL_DOCKER_UNTIL'
        expectedRestored = [long]($script:Base + 40 + 900)
        light = Get-Heartbeat 'MJOBS_LOCAL_UNTIL'
        expectedLight = [long]($script:Base + 900)
        finalBusy = [bool]$large.Busy
    }
    ''')
    assert result["missingVar"] == 0
    assert result["missingBusy"] is True
    assert result["stillBusyVar"] == 0
    assert result["stillBusy"] is True
    assert result["restored"] == result["expectedRestored"]
    assert result["finalBusy"] is False
    # The light pool was never full and its heartbeat was not rewritten.
    assert result["light"] == result["expectedLight"]


def test_light_pool_keeps_three_free_checks_at_60s_cadence(tmp_path):
    result = run_driver(tmp_path, r'''
    OfflineVars
    $script:MockRunners = @(
        (RunnerLine 'mtl-local' $true), (RunnerLine 'mtl-local' $true),
        (RunnerLine 'mtl-local-large' $false), (RunnerLine 'mtl-local-large' $false),
        (RunnerLine 'mtl-local-large' $false)
    )
    Invoke-At 0
    $zeroed = Get-Heartbeat 'MJOBS_LOCAL_UNTIL'
    HealthyRunners
    $restoreAt = -1
    $seen = @()
    foreach ($t in 20..200 | Where-Object { $_ % 20 -eq 0 }) {
        Invoke-At $t
        $v = Get-Heartbeat 'MJOBS_LOCAL_UNTIL'
        $seen += "$t=$v"
        if ($restoreAt -lt 0 -and $v -ne 0) { $restoreAt = [int]$t }
    }
    $result = [ordered]@{
        zeroed = $zeroed
        restoreAt = $restoreAt
        value = Get-Heartbeat 'MJOBS_LOCAL_UNTIL'
        expected = [long]($script:Base + 180 + 900)
        seen = $seen
    }
    ''')
    assert result["zeroed"] == 0
    # Three free checks on the light pool's 60-second clock: 60s, 120s, 180s.
    assert result["restoreAt"] == 180
    assert result["value"] == result["expected"]


@pytest.mark.parametrize("label,other", [
    ("mtl-local", "MJOBS_LOCAL_DOCKER_UNTIL"),
    ("mtl-local-large", "MJOBS_LOCAL_UNTIL"),
])
def test_two_empty_check_fallback_is_not_shortened(tmp_path, label, other):
    heartbeat = "MJOBS_LOCAL_UNTIL" if label == "mtl-local" else "MJOBS_LOCAL_DOCKER_UNTIL"
    result = run_driver(tmp_path, f'''
    OfflineVars
    HealthyRunners
    Invoke-At 0
    $initial = Get-Heartbeat '{heartbeat}'
    $initialOther = Get-Heartbeat '{other}'
    $script:MockRunners = @()
    $samples = [ordered]@{{}}
    $misses = [ordered]@{{}}
    $pool = $Pools | Where-Object {{ $_.Label -eq '{label}' }}
    foreach ($t in 20..200 | Where-Object {{ $_ % 20 -eq 0 }}) {{
        Invoke-At $t
        $samples["$t"] = Get-Heartbeat '{heartbeat}'
        $misses["$t"] = [int]$pool.Misses
    }}
    $result = [ordered]@{{
        initial = $initial
        initialOther = $initialOther
        samples = $samples
        misses = $misses
    }}
    ''')
    initial = BASE + 900
    assert result["initial"] == initial
    # No shortening: the heartbeat is still offered at 20s and 40s, before any 60s empty check.
    for t in (20, 40):
        assert result["samples"][str(t)] == initial
        assert result["misses"][str(t)] == 0
    # First empty check at 60s, second at 120s zeroes the heartbeat; unchanged from today.
    assert result["samples"]["60"] == initial
    assert result["misses"]["60"] == 1
    assert result["samples"]["120"] == 0
    assert result["misses"]["120"] == 2
    assert result["samples"]["200"] == 0


@pytest.mark.parametrize("label", ["mtl-local", "mtl-local-large"])
def test_backlog_scan_stays_3_minutes_and_hold_stays_30_minutes(tmp_path, label):
    heartbeat = "MJOBS_LOCAL_UNTIL" if label == "mtl-local" else "MJOBS_LOCAL_DOCKER_UNTIL"
    result = run_driver(tmp_path, f'''
    OfflineVars
    $script:MockWaitingTime = $script:Base - 3600
    $script:MockStaleRuns = @('12345')
    $script:MockRunners = @()
    Invoke-At 0
    $script:MockStaleRuns = @()
    $pool = $Pools | Where-Object {{ $_.Label -eq '{label}' }}
    $afterScan = Get-Heartbeat '{heartbeat}'
    $holdOffset = [long]($pool.HoldUntil.ToUnixTimeSeconds() - $script:Base)
    foreach ($t in 20..360 | Where-Object {{ $_ % 20 -eq 0 }}) {{ Invoke-At $t }}
    $scanOffsets = @($script:MockWorkflowCalls | ForEach-Object {{ [long]$_ - $script:Base }} | Sort-Object -Unique | ForEach-Object {{ [long]$_ }})
    $heartbeatAt360 = Get-Heartbeat '{heartbeat}'
    HealthyRunners
    Invoke-At 400
    foreach ($t in 420..1780 | Where-Object {{ $_ % 20 -eq 0 }}) {{ Invoke-At $t }}
    $heldAt1780 = Get-Heartbeat '{heartbeat}'
    Invoke-At 1800
    $result = [ordered]@{{
        afterScan = $afterScan
        holdOffset = $holdOffset
        scanOffsets = $scanOffsets
        heartbeatAt360 = $heartbeatAt360
        heldAt1780 = $heldAt1780
        at1800 = Get-Heartbeat '{heartbeat}'
        expected1800 = [long]($script:Base + 1800 + 900)
    }}
    ''')
    assert result["afterScan"] == 0
    assert result["holdOffset"] == 1800
    # Backlog scans at 0, 3 and 6 minutes only, despite the 20-second loop.
    assert result["scanOffsets"] == [0, 180, 360]
    assert result["heartbeatAt360"] == 0
    # Runners are back from 400s, but the 30-minute hold keeps the pool off until 1800s.
    assert result["heldAt1780"] == 0
    assert result["at1800"] == result["expected1800"]


def test_gh_calls_per_hour_stay_well_inside_rate_limit(tmp_path):
    result = run_driver(tmp_path, r'''
    OfflineVars
    HealthyRunners
    foreach ($t in 0..3580 | Where-Object { $_ % 20 -eq 0 }) { Invoke-At $t }
    $runnerCalls = @($script:MockCalls | Where-Object { $_ -like 'api --paginate orgs/M-TechLabs/actions/runners*' }).Count
    $getCalls = @($script:MockCalls | Where-Object { $_ -like 'variable get *' }).Count
    $setCalls = @($script:MockCalls | Where-Object { $_ -like 'variable set *' }).Count
    $result = [ordered]@{
        runnerCalls = [int]$runnerCalls
        getCalls = [int]$getCalls
        setCalls = [int]$setCalls
        total = [int]$script:MockCalls.Count
        largeGet = [int]@($script:MockCalls | Where-Object { $_ -like 'variable get MJOBS_LOCAL_DOCKER_UNTIL*' }).Count
        lightGet = [int]@($script:MockCalls | Where-Object { $_ -like 'variable get MJOBS_LOCAL_UNTIL*' }).Count
    }
    ''')
    # One healthy hour (180 20-second ticks): 180 runner lookups, 180 large + 60 light
    # variable reads, and 11 large + 9 light heartbeat refreshes.
    assert result["runnerCalls"] == 180
    assert result["largeGet"] == 180
    assert result["lightGet"] == 60
    assert result["getCalls"] == 240
    assert result["setCalls"] == 20
    assert result["total"] == 440
    # GitHub REST limits: 5,000/hour for the signed-in user, 1,000/hour for a repo token.
    assert result["total"] < 1000
    assert result["total"] * 100 < 5000 * 10  # under 10% of the user limit
