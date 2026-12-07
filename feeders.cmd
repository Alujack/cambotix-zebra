@echo off
rem Starts all feeders in one terminal window (one tab each). See scripts\feeders.ps1.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\feeders.ps1"
