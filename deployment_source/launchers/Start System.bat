@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Start-System.ps1" -Mode Status %*
if errorlevel 1 pause
