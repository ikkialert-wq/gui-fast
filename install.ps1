[CmdletBinding()]
param([switch]$RegisterTask, [string]$TaskName = 'GuiFastLocal')
$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath $PSScriptRoot
try {
    python -m venv .venv
    if ($LASTEXITCODE) { throw 'Failed to create the Python environment' }
    & .\.venv\Scripts\python.exe -m pip install -r requirements.txt
    if ($LASTEXITCODE) { throw 'Dependency installation failed' }
    if ($RegisterTask) {
        $runner = Join-Path $PSScriptRoot 'gui_fast_run.ps1'
        $action = New-ScheduledTaskAction -Execute "$PSHOME\powershell.exe" -Argument ('-NoProfile -NonInteractive -WindowStyle Hidden -File "' + $runner + '"') -WorkingDirectory $PSScriptRoot
        $user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
        $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
        $settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew
        Register-ScheduledTask -TaskName $TaskName -Action $action -Principal $principal -Settings $settings
    }
} finally {
    Pop-Location
}
