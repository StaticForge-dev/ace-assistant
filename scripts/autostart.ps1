# Ace-Autostart (M7): ein Eintrag unter HKCU\...\Run (nur dieser Benutzer, keine Systemeinstellung, jederzeit
param([Parameter(Mandatory = $true)][ValidateSet('an', 'aus', 'status')][string]$Aktion)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$start = Join-Path $repo 'start-ace.cmd'
$runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$name = 'Ace'
$oldLink = Join-Path ([Environment]::GetFolderPath('Startup')) 'Ace.lnk'
$ps = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
# Start-Process keeps start-ace.cmd minimized (a Run value has no window style of its own)
$command = "`"$ps`" -NoProfile -WindowStyle Hidden -Command `"Start-Process -FilePath '$start' " +
    "-WorkingDirectory '$repo' -WindowStyle Minimized`""

# Task Manager -> Autostart can switch the entry off while the Run value stays (first byte odd = off, Codex 23.12)
$approvedKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run'

function Test-SwitchedOff {
    $flag = (Get-ItemProperty -Path $approvedKey -Name $name -ErrorAction SilentlyContinue).$name
    return ($flag -is [byte[]]) -and ($flag.Length -gt 0) -and (($flag[0] % 2) -eq 1)
}

function Save-RunKey {
    $key = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey('Software\Microsoft\Windows\CurrentVersion\Run', $true)
    try { $key.Flush() } finally { $key.Close() }
}

function Remove-OldLink {
    if (Test-Path -LiteralPath $oldLink) {
        Remove-Item -LiteralPath $oldLink -Confirm:$false
        Write-Output "Alte Verknuepfung entfernt: $oldLink"
    }
}

switch ($Aktion) {
    'an' {
        if (-not (Test-Path -LiteralPath $start)) { throw "start-ace.cmd fehlt in $repo" }
        if ($repo.Contains("'")) { throw "Pfad mit Apostroph wird nicht unterstuetzt: $repo" }
        if (-not (Test-Path -LiteralPath $runKey)) { New-Item -Path $runKey -Force | Out-Null }
        New-ItemProperty -Path $runKey -Name $name -Value $command -PropertyType String -Force | Out-Null
        Save-RunKey
        if (Test-SwitchedOff) {  # Noah's own `an` wins over an old "Deaktiviert" in the Task Manager
            Remove-ItemProperty -Path $approvedKey -Name $name -Confirm:$false
            Write-Output 'War im Task-Manager deaktiviert - wieder aktiviert.'
        }
        Remove-OldLink
        Write-Output "Autostart AN: $runKey\$name"
    }
    'aus' {
        $hadValue = $null -ne (Get-ItemProperty -Path $runKey -Name $name -ErrorAction SilentlyContinue)
        $had = $hadValue -or (Test-Path -LiteralPath $oldLink)
        if ($hadValue) { Remove-ItemProperty -Path $runKey -Name $name -Confirm:$false; Save-RunKey }  # Codex 23.13
        Remove-OldLink
        if ($had) { Write-Output 'Autostart AUS.' } else { Write-Output 'Autostart war schon aus.' }
    }
    'status' {
        $value = (Get-ItemProperty -Path $runKey -Name $name -ErrorAction SilentlyContinue).$name
        if ($value -and (Test-SwitchedOff)) { Write-Output "Autostart ist AUS (im Task-Manager deaktiviert) - einmal 'an' ausfuehren." }
        elseif ($value) { Write-Output "Autostart ist AN ($runKey\$name)" }
        elseif (Test-Path -LiteralPath $oldLink) { Write-Output 'Autostart ist AN (alte Verknuepfung)' }
        else { Write-Output 'Autostart ist AUS.' }
        if ($value -and $value -ne $command) { Write-Output "Achtung: Eintrag weicht ab - einmal 'an' ausfuehren." }
        if (Test-Path -LiteralPath $oldLink) { Write-Output "Alte Verknuepfung liegt noch da ($oldLink) - einmal 'an' ausfuehren." }
    }
}
