@echo off
setlocal
cd /d "%~dp0"
if not defined SystemRoot set "SystemRoot=C:\Windows"
set "SYS32=%SystemRoot%\System32"
set "PATHEXT=.COM;.EXE;.BAT;.CMD"
set "LOG=%~dp0data\start-ace.log"
if not exist "%~dp0data" mkdir "%~dp0data"

for /f "tokens=2,*" %%A in ('%SYS32%\reg.exe query "HKCU\Environment" /v Path 2^>nul ^| %SYS32%\find.exe "REG_"') do set "USERPATH=%%B"
for /f "tokens=2,*" %%A in ('%SYS32%\reg.exe query "HKLM\SYSTEM\CurrentControlSet\Control\Session Manager\Environment" /v Path 2^>nul ^| %SYS32%\find.exe "REG_"') do set "SYSPATH=%%B"
for /f "tokens=2,*" %%A in ('%SYS32%\reg.exe query "HKCU\Volatile Environment" /v APPDATA 2^>nul ^| %SYS32%\find.exe "REG_"') do set "APPDATA=%%B"
for /f "tokens=2,*" %%A in ('%SYS32%\reg.exe query "HKCU\Volatile Environment" /v USERPROFILE 2^>nul ^| %SYS32%\find.exe "REG_"') do set "USERPROFILE=%%B"
call set "PATH=%SYS32%;%SystemRoot%;%SYSPATH%;%USERPATH%;%APPDATA%\npm;%USERPROFILE%\.local\bin;C:\Program Files\nodejs;%PATH%"
if /i "%~1"=="voice" goto :voice

echo Ace startet ... (Log: %LOG%)
echo [%date% %time%] start-ace %* > "%LOG%"

set "HUD=%~dp0apps\hud"
set "VITE=%HUD%\node_modules\.bin\electron-vite.cmd"
if not exist "%VITE%" (
  set "ERR=HUD-Werkzeuge fehlen - einmal pnpm install im Ordner %~dp0 ausfuehren"
  goto :fail
)
%SYS32%\where.exe node.exe >nul 2>nul
if errorlevel 1 (
  set "ERR=Node.js nicht gefunden (erwartet unter C:\Program Files\nodejs)"
  goto :fail
)
%SYS32%\where.exe uv.exe >nul 2>nul
if errorlevel 1 (
  set "ERR=uv nicht gefunden"
  goto :fail
)

if /i "%~1"=="hud" goto :hud
rem a second full start (double click while the autostart runs) would build and open a second HUD (Codex 23.11)
rem listening = foreign address 0.0.0.0:0 (the state word is localized: ABHOEREN on German Windows)
%SYS32%\netstat.exe -ano -p TCP | %SYS32%\findstr.exe /r /c:"127\.0\.0\.1:8766  *0\.0\.0\.0:0 " >nul
if not errorlevel 1 (
  echo Ace laeuft schon. Nur Ace-OS neu oeffnen: start-ace.cmd hud
  echo [%date% %time%] schon gestartet - abgebrochen >> "%LOG%"
  exit /b 0
)
echo Stimme startet in eigenem Fenster "Ace Stimme" ...
start "Ace Stimme" %SYS32%\cmd.exe /k ""%~f0" voice"

:hud
echo HUD wird gebaut ...
pushd "%HUD%"
call "%VITE%" build >> "%LOG%" 2>&1
if errorlevel 1 (
  popd
  set "ERR=HUD-Build fehlgeschlagen"
  goto :fail
)
echo HUD startet. Dieses Fenster offen lassen - Ace aus: Strg+C hier und im Fenster "Ace Stimme".
call "%VITE%" preview >> "%LOG%" 2>&1
if errorlevel 1 (
  popd
  set "ERR=HUD ist mit Fehler beendet"
  goto :fail
)
popd
exit /b 0

:voice
set "ACE_RESTARTABLE=1"
set "WACH="
:voice_again
uv.exe run ace voice serve %WACH%
if "%errorlevel%"=="75" (
  echo Ace startet neu ...
  set "WACH=--wach"
  goto :voice_again
)
exit /b

:fail
echo.
echo FEHLER: %ERR%
echo Letzte Zeilen aus %LOG%:
%SYS32%\WindowsPowerShell\v1.0\powershell.exe -NoProfile -Command "Get-Content -LiteralPath '%LOG%' -Tail 15"
echo.
echo Bitte Screenshot an Claude schicken.
pause
exit /b 1
