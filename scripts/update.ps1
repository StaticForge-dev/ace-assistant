# Ace-Update (M7): bringt die Umgebung exakt auf den Stand des Repos (uv.lock / pnpm-lock.yaml), prüft ALLES
# und sichert vorher die Daten. Läuft nur, wenn Ace beendet ist (die Pakete werden an Ort und Stelle getauscht).
#
#   powershell -ExecutionPolicy Bypass -File scripts\update.ps1
#
# Ace hat kein Remote-Repo: neue Stände kommen als Commits von Claude in dieses Repo. Das Skript ändert keinen
# Code und keine Lock-Dateien (--frozen / --no-sync), es installiert nur die darin festgelegten Versionen.
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $repo

function Step([string]$Name, [scriptblock]$Block) {
    Write-Output "== $Name"
    & $Block
    if ($LASTEXITCODE -ne 0) {
        Write-Output "FEHLER bei: $Name - Update abgebrochen. Ace NICHT starten, Screenshot an Claude."
        exit 1
    }
}

$listening = Get-NetTCPConnection -LocalPort 8766 -State Listen -ErrorAction SilentlyContinue
# also the HUD alone, the start window between two voice starts, a voice server still starting (Codex 23.09)
$own = @((Join-Path $repo '.venv\'), (Join-Path $repo 'node_modules\'))  # pnpm keeps electron.exe in the root store
$running = Get-CimInstance Win32_Process | Where-Object {
    $exe = $_.ExecutablePath
    ($exe -and @($own | Where-Object { $exe.StartsWith($_, [StringComparison]::OrdinalIgnoreCase) }).Count -gt 0) -or
    ($_.CommandLine -and $_.CommandLine -like '*start-ace.cmd*')
}
if ($listening -or $running) {
    Write-Output 'Ace laeuft noch (Stimme, HUD oder Startfenster). Bitte erst beenden (Strg+C in beiden Fenstern), dann erneut.'
    exit 1
}
$dirty = git status --porcelain
if ($LASTEXITCODE -ne 0) {  # empty output of a failed git is not "clean" (Codex 23.10)
    Write-Output 'git status ging nicht - Update abgebrochen.'
    exit 1
}
if ($dirty) {
    Write-Output 'Es gibt ungesicherte Aenderungen im Repo (Claude arbeitet vielleicht gerade) - Update abgebrochen.'
    exit 1
}
Write-Output ("Stand: " + (git log --oneline -1))

Step 'Daten sichern' { uv run --no-sync python -m ace_desktop.backup create }
Step 'Python-Pakete (uv.lock, unveraendert)' { uv sync --frozen }
Step 'HUD-Pakete (pnpm-lock.yaml, unveraendert)' { pnpm install --frozen-lockfile }
Step 'Python-Tests' { uv run --no-sync pytest -q -p no:warnings }
Step 'HUD-Tests' { pnpm --dir apps/hud exec vitest run }
Step 'HUD-Typen' { pnpm --dir apps/hud exec tsc --noEmit -p tsconfig.web.json }

Write-Output ''
Write-Output 'Update fertig, alle Tests gruen. Jetzt start-ace.cmd doppelklicken.'
