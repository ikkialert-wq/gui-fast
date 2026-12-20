# Interactive scheduled task runner. Keep this directory private.
chcp 65001 | Out-Null
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONUTF8 = "1"
$ops = $PSScriptRoot
$py = Join-Path $ops ".venv\Scripts\python.exe"
$gf    = Join-Path $ops "gui_fast.py"
$ins   = Join-Path $ops "gui_fast_instruction.json"
$res   = Join-Path $ops "gui_fast_result.json"
$done  = Join-Path $ops "gui_fast_done.txt"
$log   = Join-Path $ops "gui_fast_stdout.log"
$lockP = Join-Path $ops "gui_fast.lock"
$curP  = Join-Path $ops "gui_fast_current.json"
$reqRoot = Join-Path $ops "requests"
$HardLimitSec = 360
$LockWaitSec  = 30
$utf8 = New-Object System.Text.UTF8Encoding($false)
Set-Location $ops

function Write-Text($path, $text) { [System.IO.File]::WriteAllText($path, $text, $utf8) }
function Esc($s) { ($s -replace '\\', '\\' -replace '"', '\"' -replace "`r", ' ' -replace "`n", ' ') }
function Fail-Json($rid, $msg, $extra) {
    $r = if ($rid) { '"' + (Esc $rid) + '"' } else { 'null' }
    $x = if ($extra) { ', ' + $extra } else { '' }
    '{"ok": false, "request_id": ' + $r + ', "execution_id": null, "mode": null, "steps": [], "executed_steps": 0, "total_ms": 0, "result_text": null, "retries": 0, "restarts": 0, "screenshot": null, "error": "' + (Esc $msg) + '"' + $x + '}'
}
function Sha256-Hex([byte[]]$bytes) {
    $h = [System.Security.Cryptography.SHA256]::Create()
    try { -join ($h.ComputeHash($bytes) | ForEach-Object { $_.ToString('x2') }) } finally { $h.Dispose() }
}
$script:runLog = $null
function RLog($msg) {
    if ($script:runLog) { try { [System.IO.File]::AppendAllText($script:runLog, "$(Get-Date -Format o) $msg`r`n", $utf8) } catch { } }
}
function Publish($resultText, $code, $rid, $dup, $reqDir) {
    # request folder first, legacy files last (gui_fast_done.txt is the very last write)
    if ($reqDir) {
        if ($dup -ne "true") {   # $dup is the string "true"/"false" (a non-empty string is always truthy)
            Write-Text (Join-Path $reqDir "result.json") $resultText
            Write-Text (Join-Path $reqDir "done.txt") "EXIT=$code`r`nREQUEST_ID=$rid`r`n"
        }
    }
    Write-Text $res $resultText
    Write-Text $done "EXIT=$code`r`nREQUEST_ID=$rid`r`nDUPLICATE=$dup`r`n"
}
# 'none' (nothing stored) / 'mismatch' (stored instruction differs) / 'dup' (same instruction, finished) / 'same' (same, not finished)
function Check-Stored($reqDir, $sha) {
    $si = Join-Path $reqDir "instruction.json"; $ss = Join-Path $reqDir "instruction.sha256"
    $hasAny = (Test-Path (Join-Path $reqDir "result.json")) -or (Test-Path (Join-Path $reqDir "done.txt")) -or (Test-Path (Join-Path $reqDir "started.txt"))
    $stored = $null
    if (Test-Path $ss) { $stored = ([System.IO.File]::ReadAllText($ss, $utf8)).Trim().ToLower() }
    elseif (Test-Path $si) { $stored = Sha256-Hex ([System.IO.File]::ReadAllBytes($si)) }
    if ($stored -eq $null) {
        if ($hasAny) { $script:storedSha = '(missing)'; return 'mismatch' }   # cannot prove it is the same request
        return 'none'
    }
    $script:storedSha = $stored
    if ($stored -ne $sha) { return 'mismatch' }
    if ((Test-Path (Join-Path $reqDir "result.json")) -and (Test-Path (Join-Path $reqDir "done.txt"))) { return 'dup' }
    return 'same'
}
function Handle-Stored($rid, $reqDir, $sha) {
    $st = Check-Stored $reqDir $sha
    if ($st -eq 'mismatch') {
        $msg = "instruction_mismatch: request_id $rid already exists with a different instruction (stored sha256=$($script:storedSha), received sha256=$sha). Stored result NOT returned, nothing executed. Use a NEW request_id."
        Publish (Fail-Json $rid $msg ('"instruction_mismatch": true, "stored_sha256": "' + $script:storedSha + '", "received_sha256": "' + $sha + '"')) 1 $rid "false" $null
        return $true
    }
    if ($st -eq 'dup') {
        $d = Join-Path $reqDir "done.txt"
        $code = ((Get-Content $d -Encoding utf8 | Select-String '^EXIT=') -replace 'EXIT=', '') | Select-Object -First 1
        Publish ([System.IO.File]::ReadAllText((Join-Path $reqDir "result.json"), $utf8)) $code $rid "true" $reqDir
        return $true
    }
    return $false
}

Remove-Item $done -ErrorAction SilentlyContinue
Remove-Item $res -ErrorAction SilentlyContinue

# ---- read the instruction ONCE (the bytes are what gets hashed, copied and executed)
$raw = $null
try { $raw = [System.IO.File]::ReadAllBytes($ins) } catch { }
if ($raw -eq $null) { Publish (Fail-Json $null "runner: cannot read gui_fast_instruction.json" $null) 1 "" "false" $null; exit 1 }
$sha = Sha256-Hex $raw
$rid = $null; $parseErr = $null
try {
    # NOTE: Windows PowerShell 5.1 ConvertFrom-Json ACCEPTS duplicate keys (measured 2026-12-05). This parse is only
    # used to read request_id; gui_fast.py load_strict (object_pairs_hook) rejects duplicate keys before any step.
    $j = [System.Text.Encoding]::UTF8.GetString($raw).TrimStart([char]0xFEFF) | ConvertFrom-Json -ErrorAction Stop
    if ($j.request_id -is [string] -and $j.request_id -cmatch '^[A-Za-z0-9_-]{1,64}\z') { $rid = $j.request_id.ToLowerInvariant() }
} catch { $parseErr = $_.Exception.Message }
if ($parseErr) {
    Publish (Fail-Json $null "validation: instruction JSON rejected by the runner (invalid JSON): $parseErr. Nothing executed." ('"received_sha256": "' + $sha + '"')) 1 "" "false" $null
    exit 1
}
if (-not $rid) {
    Publish (Fail-Json $null "validation: request_id is required (string, 1..64 chars [A-Za-z0-9_-]); there is no automatic id. Nothing executed." ('"received_sha256": "' + $sha + '"')) 1 "" "false" $null
    exit 1
}
$reqDir = Join-Path $reqRoot $rid
if (Handle-Stored $rid $reqDir $sha) { exit 0 }

# ---- exclusive lock (handle held with FileShare.None; DeleteOnClose removes it even if this process dies)
$lock = $null
$end = (Get-Date).AddSeconds($LockWaitSec)
while ($true) {
    try {
        $lock = New-Object System.IO.FileStream($lockP, [System.IO.FileMode]::OpenOrCreate, [System.IO.FileAccess]::ReadWrite,
                                               [System.IO.FileShare]::None, 4096, [System.IO.FileOptions]::DeleteOnClose)
        break
    } catch { }
    if ((Get-Date) -gt $end) { break }
    Start-Sleep -Milliseconds 200
}
$wroteCurrent = $false
try {
    if (Handle-Stored $rid $reqDir $sha) { exit 0 }      # finished by the run we waited for (or mismatch)
    if ($lock -eq $null) {
        Publish (Fail-Json $rid "busy: another gui_fast run holds gui_fast.lock (waited $LockWaitSec s); not executed" $null) 1 $rid "false" $null
        exit 1
    }
    $b = $utf8.GetBytes("pid=$PID request_id=$rid at=$(Get-Date -Format o)"); $lock.Write($b, 0, $b.Length); $lock.Flush()

    if (Test-Path (Join-Path $reqDir "started.txt")) {
        # started earlier, never finished: do NOT run again (inputs/saves may already have happened)
        $p = Join-Path $reqDir "progress.json"
        $extra = '"previous_progress": ' + $(if (Test-Path $p) { [System.IO.File]::ReadAllText($p, $utf8) } else { 'null' })
        $msg = "request_id $rid was started before but did not complete (killed/crashed?). NOT re-executed to avoid double input. Check previous_progress / the app state, then send a NEW request_id."
        Publish (Fail-Json $rid $msg $extra) 1 $rid "false" $null
        exit 1
    }
    New-Item -ItemType Directory -Force $reqDir | Out-Null
    $script:runLog = Join-Path $reqDir "runner.log"
    $insRun = Join-Path $reqDir "instruction.json"
    [System.IO.File]::WriteAllBytes($insRun, $raw)
    Write-Text (Join-Path $reqDir "instruction.sha256") $sha
    Write-Text (Join-Path $reqDir "started.txt") "pid=$PID at=$(Get-Date -Format o)"
    $resRun = Join-Path $reqDir "result.run.json"
    $prog = Join-Path $reqDir "progress.json"
    $soF = Join-Path $reqDir "stdout.log"; $seF = Join-Path $reqDir "stderr.log"
    Remove-Item $resRun -ErrorAction SilentlyContinue
    $startedAt = Get-Date -Format o
    Write-Text $curP ('{"request_id": "' + $rid + '", "runner_pid": ' + $PID + ', "python_pid": null, "started_at": "' + $startedAt + '"}')
    $wroteCurrent = $true
    RLog "start request_id=$rid sha256=$sha runner_pid=$PID"

    $a = '"' + $gf + '" "' + $insRun + '" "' + $resRun + '" --expect-request-id "' + $rid + '" --progress "' + $prog + '" --ledger-dir "' + $reqDir + '"'
    $code = 99
    # stdout / stderr go straight to files: the runner never waits on a pipe
    $proc = Start-Process -FilePath $py -ArgumentList $a -WorkingDirectory $ops -RedirectStandardOutput $soF -RedirectStandardError $seF -WindowStyle Hidden -PassThru
    $null = $proc.Handle   # keep the handle so ExitCode is available
    Write-Text $curP ('{"request_id": "' + $rid + '", "runner_pid": ' + $PID + ', "python_pid": ' + $proc.Id + ', "started_at": "' + $startedAt + '"}')
    RLog "python started pid=$($proc.Id)"
    $killed = $false; $killInfo = $null
    if (-not $proc.WaitForExit($HardLimitSec * 1000)) {
        $killed = $true
        $killErr = $null
        try { $proc.Kill() } catch { $killErr = $_.Exception.Message }
        $exited = $false
        try { $exited = $proc.WaitForExit(10000) } catch { $killErr = "$killErr / WaitForExit: $($_.Exception.Message)" }
        $killInfo = @{ kill_error = $killErr; exited_after_kill = $exited }
        RLog "hard limit $HardLimitSec s reached: Kill error=$killErr exited_after_kill=$exited"
    } else {
        $code = $proc.ExitCode
        RLog "python exited code=$code"
    }
    $outText = ""
    try { $outText = [System.IO.File]::ReadAllText($soF, $utf8) + "`r`n" + [System.IO.File]::ReadAllText($seF, $utf8) } catch { }
    Write-Text $log $outText

    if ($killed) {
        $ke = if ($killInfo.kill_error) { '"' + (Esc $killInfo.kill_error) + '"' } else { 'null' }
        $extra = '"runner_kill": {"kill_error": ' + $ke + ', "exited_after_kill": ' + $killInfo.exited_after_kill.ToString().ToLower() + '}, "previous_progress": ' + $(if (Test-Path $prog) { [System.IO.File]::ReadAllText($prog, $utf8) } else { 'null' })
        $state = if ($killInfo.exited_after_kill) { "was killed (exit confirmed)" } else { "Kill FAILED or exit NOT confirmed within 10 s (process may still be running)" }
        $text = Fail-Json $rid "runner: gui_fast.py exceeded the hard limit ($HardLimitSec s) and $state; see previous_progress for steps already done" $extra
        $code = 98
    } elseif (Test-Path $resRun) {
        $text = [System.IO.File]::ReadAllText($resRun, $utf8)
    } else {
        # killed from outside (e.g. external timeout) or crashed: keep the operated range
        $extra = '"exit_code": ' + $code + ', "previous_progress": ' + $(if (Test-Path $prog) { [System.IO.File]::ReadAllText($prog, $utf8) } else { 'null' })
        $text = Fail-Json $rid "gui_fast.py ended without a result (killed or crashed; exit=$code). Steps may have run partly: see previous_progress. Do not re-send this request_id blindly." $extra
    }
    Publish $text $code $rid "false" $reqDir
    RLog "published exit=$code"
    Remove-Item $resRun -ErrorAction SilentlyContinue
} finally {
    if ($wroteCurrent) {
        try {
            $c = [System.IO.File]::ReadAllText($curP, $utf8) | ConvertFrom-Json
            if ($c.request_id -eq $rid -and $c.runner_pid -eq $PID) { Remove-Item $curP -ErrorAction SilentlyContinue }
        } catch { }
    }
    if ($lock -ne $null) { $lock.Dispose() }
}
