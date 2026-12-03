@echo off
cd /d "%~dp0"
if not exist "FIELD.exe" if not exist "FIELD.pending.exe" powershell.exe -NoProfile -File "%~dp0bridge\build.ps1"
set "FIELD_EXE=FIELD.exe"
if exist "FIELD.pending.exe" set "FIELD_EXE=FIELD.pending.exe"
if not exist "%FIELD_EXE%" goto failed
"%~dp0%FIELD_EXE%"
if errorlevel 1 goto failed
exit /b 0
:failed
echo FIELD could not start. Check the error above.
pause
