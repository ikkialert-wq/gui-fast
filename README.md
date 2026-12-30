# gui_fast

Run a sequence of Windows desktop operations from one JSON file. An automation script or a supervised agent can launch an app, locate controls, set values, invoke buttons and check text or files. Each run produces a structured result and a progress log.

## Quick start

Use Windows 11 x64, an unlocked interactive session, Windows PowerShell 5.1 and 64-bit CPython 3.10, 3.12, or 3.14 with pip and venv. Tested with CPython 3.10.10, 3.12.10, and 3.14.10 on Windows. Run `python --version` to confirm it reports CPython 3.10, 3.12, or 3.14. Use a private writable local folder. Review the scripts and follow your organization's script execution policy. From that folder, run

```powershell
.\install.ps1
```

This creates a local virtual environment and downloads the pinned packages from your configured Python package index. Windows provides UI Automation and Win32. The COM bridge requires comtypes 1.5.0. Pillow 13.0.0 enables WebP failure screenshots. For a minimal environment, create the venv and install only comtypes. Screenshot failures are then recorded in the result.

### If script execution is blocked

If PowerShell blocks `.\install.ps1`, check the active execution policies first:

```powershell
Get-ExecutionPolicy -List
```

If a machine or group policy set by your organization (`MachinePolicy` or `UserPolicy`) blocks script execution, contact your administrator. Do not try to circumvent that policy.

To allow local scripts for your user account, run this in Windows PowerShell:

```powershell
Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned
```

If you downloaded `install.ps1`, inspect it before unblocking it:

```powershell
Unblock-File .\install.ps1
```

Then run `.\install.ps1`.

### First run

[examples/smoke.json](examples/smoke.json) initializes UI Automation and waits 10 ms without launching an app or sending input.

```powershell
.\.venv\Scripts\python.exe gui_fast.py examples\smoke.json result.json
Get-Content -Raw -Encoding UTF8 result.json | ConvertFrom-Json | Select-Object ok,request_id,executed_steps
```

Expect `True demo 1`. Exit codes are 0 for success, 1 for failure and 2 for usage errors. The direct CLI executes on every call.

### Calculator example

[examples/calculator.json](examples/calculator.json) clears Windows Calculator, computes 7 × 8, checks that the display contains `56`, and reads the result.

Before running it, set `app.window.name` to match your Windows display language (`Calculator` in English or `電卓` in Japanese). If you omit the name and multiple windows match `ApplicationFrameWindow`, gui_fast stops safely because the target is ambiguous.

```powershell
.\.venv\Scripts\python.exe gui_fast.py examples\calculator.json result.json
```

### Optional on-demand task

To install and register in one command, run `.\install.ps1 -RegisterTask` in Windows PowerShell 5.1. Task registration requires permission to create tasks. The task runs at limited privilege as the signed-in user, with no automatic trigger. Keep the folder in place. Use `-TaskName` to choose an unused name if needed.

```powershell
Copy-Item examples\smoke.json gui_fast_instruction.json
Start-ScheduledTask -TaskName GuiFastLocal
```

On the first run wait for `requests\demo\done.txt`, then inspect `requests\demo\result.json` for the same values. Check `gui_fast_done.txt` for duplicate status. If no result appears, check Task Scheduler history, script policy and the request logs before retrying. Remove the task with `Unregister-ScheduledTask -TaskName GuiFastLocal`.

## Writing instructions

Use UTF-8 JSON. Give each new operation a unique case-insensitive request ID of 1?64 ASCII letters, digits, underscores or hyphens. Avoid Windows device names. Supply an app window class or name and an ordered list of steps. Inspect the target with a UI Automation inspector. For example, replace the smoke step with this read-only check after adapting the window and control identifiers to your app.

```json
{"action":"verify_text","target":{"automation_id":"Status"},"equals":"Ready"}
```

Use `uia` for control patterns. In `coord` mode physical clicks require verification. See [docs/actions.md](docs/actions.md) for the full list of actions, parameters, and mode rules (defined by `SCHEMA` and `validate` in [gui_fast.py](gui_fast.py)).

## Safety and limits

- Review every instruction, including agent output. It can launch programs and change data with your privileges. See [SECURITY.md](SECURITY.md).
- Validation rejects duplicate keys and unknown actions before execution. Window ownership and element identity checks reduce targeting errors. Physical clicks recheck geometry and hit targets.
- A byte lock protects each ledger through execution. A competing run fails closed. Reservations are flushed before input. Each click step allows at most three attempts and each request allows two restarts. A crash can consume an attempt. The deadline defaults to 120 seconds and caps at 300. Blocking native calls can outlast it. The task runner has a separate 360-second cutoff.
- Counts apply to one ledger and step identity (index, action and step content). The CLI defaults to a temporary per-ID directory outside the requests tree. Use `--ledger-dir` with a dedicated persistent directory per request. Changing directories, deleting state or editing steps can reset protection.
- The task runner stores instructions under `requests/<id>/`. Identical bytes reuse a completed result. Changed bytes or an interrupted request stop replay. Inspect progress and actual app state before assigning a new ID.
- Windows only. Serialize all jobs, including different IDs. Keep hands off the desktop while running. Focus changes, elevated windows, inaccessible controls and app-specific UI changes can cause errors. Cleanup covers the direct child on launch failure. Forced termination and detached processes can leave apps running.

## Development

Run `python -B -m unittest discover -s tests -v` on Windows without opening a target app. See [CONTRIBUTING.md](CONTRIBUTING.md).

AI tools assisted with code generation, defect fixes, tests and documentation. Review and test workflows on disposable data before use.

MIT licensed. See [LICENSE](LICENSE).
