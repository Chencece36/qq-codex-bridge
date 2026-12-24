# Windows PowerShell 5.1 or PowerShell 7. Run in a normal current-user shell.
[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)][ValidateSet('Install', 'Status', 'Remove')][string]$Action,
    [Parameter(Mandatory)][ValidateSet('Worker', 'Desktop')][string]$Component,
    [string]$Pythonw
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Get-BridgeExecutable([string]$Path, [string]$Name) {
    if ($Path -notmatch '^[A-Za-z]:[\\/]' -or $Path.Contains('%')) {
        throw "Provide an absolute local path to $Name."
    }
    $file = Get-Item -LiteralPath $Path
    if ($file.PSIsContainer -or $file.Name -ne $Name) {
        throw "Expected a file named $Name."
    }
    return $file.FullName
}

$root = Split-Path -Parent $PSScriptRoot
$entryName = if ($Component -eq 'Worker') { 'worker.py' } else { 'desktop_watch.py' }
$entry = Join-Path $root "mobile_codex\$entryName"
$arguments = '-I -B "{0}"' -f $entry
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$digest = [Security.Cryptography.SHA256]::Create()
try {
    $bytes = [Text.Encoding]::UTF8.GetBytes($sid + '|' + $root.ToUpperInvariant())
    $id = [BitConverter]::ToString($digest.ComputeHash($bytes)).Replace('-', '').Substring(0, 20)
} finally {
    $digest.Dispose()
}
$taskName = "QQCodexBridge-$id-" + $Component.ToLowerInvariant()
$marker = "qq-codex-bridge/windows-autostart/v1/$taskName"

$scheduler = New-Object -ComObject 'Schedule.Service'
$scheduler.Connect()
$folder = $scheduler.GetFolder('\')
$task = $null
try {
    $task = $folder.GetTask($taskName)
} catch {
    # Only ERROR_FILE_NOT_FOUND means the generated name is available.
    if ($_.Exception.GetBaseException().HResult -ne -2147024894) { throw }
}

if ($task) {
    $definition = $task.Definition
    $owner = $definition.Principal.UserId
    if ($owner -ne $sid) {
        $owner = [Security.Principal.NTAccount]::new($owner).Translate([Security.Principal.SecurityIdentifier]).Value
    }
    if ($owner -ne $sid -or $definition.RegistrationInfo.Source -cne $marker -or
        $definition.Actions.Count -ne 1 -or $definition.Actions.Item(1).Type -ne 0 -or
        $definition.Actions.Item(1).Arguments -ne $arguments -or
        $definition.Actions.Item(1).WorkingDirectory -ne $root -or
        [IO.Path]::GetFileName($definition.Actions.Item(1).Path) -ne 'pythonw.exe') {
        throw "Task identity mismatch. Leaving $taskName unchanged."
    }
    if ($Action -eq 'Remove') {
        if ($PSCmdlet.ShouldProcess($taskName, 'Remove this logon task')) {
            $folder.DeleteTask($taskName, 0)
            Write-Output "Removed $taskName. An existing process may run until sign-out."
        }
        return
    }
    if ($Action -eq 'Install') { throw "Already installed. Remove $taskName before reinstalling." }
    $state = @('unknown', 'disabled', 'queued', 'ready', 'running')[[int]$task.State]
    Write-Output "$taskName is $state"
    return
}
if ($Action -ne 'Install') {
    Write-Output "$taskName is not installed"
    return
}

$exe = Get-BridgeExecutable $Pythonw 'pythonw.exe'
if ($root -notmatch '^[A-Za-z]:[\\/]' -or $root.Contains('%') -or
    -not (Test-Path -LiteralPath $entry -PathType Leaf)) {
    throw 'Use an intact checkout in a local folder without percent signs.'
}
$aliasName = [Environment]::GetEnvironmentVariable('CODEX_BRIDGE_SSH', 'User')
if ($aliasName -cnotmatch '^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\z') {
    throw 'Set CODEX_BRIDGE_SSH in the current user environment first.'
}
if ($Component -eq 'Worker') {
    $cli = [Environment]::GetEnvironmentVariable('CODEX_BRIDGE_CLI', 'User')
    $null = Get-BridgeExecutable $cli 'codex.exe'
}
if (-not $PSCmdlet.ShouldProcess($taskName, 'Install for the next current-user logon')) { return }

$definition = $scheduler.NewTask(0)
$definition.RegistrationInfo.Source = $marker
$definition.RegistrationInfo.Description = "QQ Codex Bridge ($Component), current user logon."
$definition.Principal.UserId = $sid
$definition.Principal.LogonType = 3  # TASK_LOGON_INTERACTIVE_TOKEN
$definition.Principal.RunLevel = 0   # TASK_RUNLEVEL_LUA
$trigger = $definition.Triggers.Create(9)  # TASK_TRIGGER_LOGON
$trigger.UserId = $sid
$exec = $definition.Actions.Create(0)
$exec.Path = $exe
$exec.Arguments = $arguments
$exec.WorkingDirectory = $root
$definition.Settings.ExecutionTimeLimit = 'PT0S'
$definition.Settings.MultipleInstances = 2  # TASK_INSTANCES_IGNORE_NEW
$definition.Settings.DisallowStartIfOnBatteries = $false
$definition.Settings.StopIfGoingOnBatteries = $false
# TASK_CREATE fails on a collision, including a race after GetTask().
$null = $folder.RegisterTaskDefinition($taskName, $definition, 2, $sid, $null, 3, $null)
Write-Output "Installed $taskName for the next sign-in."
