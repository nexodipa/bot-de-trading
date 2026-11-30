@echo off
chcp 65001 >nul
title Proyecto Fehu - Lanzador Centro de Control
cd /d "%~dp0"

REM Asegurar que el servidor en puerto 8770 y el live-loop esten activos via Watchdog
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\fehu_watchdog.ps1" -Once >nul 2>&1

REM Esperar brevemente si recien levanto el puerto 8770
powershell -NoProfile -Command "for ($i=0; $i -lt 10; $i++) { try { $c = New-Object System.Net.Sockets.TcpClient('127.0.0.1', 8770); $c.Close(); break } catch { Start-Sleep -Milliseconds 350 } }" >nul 2>&1

set "APP_URL=http://127.0.0.1:8770/fehu"

REM Abrir como ventana de aplicacion nativa (sin barra de direcciones) en Edge o Chrome
if exist "%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe" (
    start "" "%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe" --app=%APP_URL%
    exit /b 0
)
if exist "%ProgramFiles%\Microsoft\Edge\Application\msedge.exe" (
    start "" "%ProgramFiles%\Microsoft\Edge\Application\msedge.exe" --app=%APP_URL%
    exit /b 0
)
if exist "%ProgramFiles%\Google\Chrome\Application\chrome.exe" (
    start "" "%ProgramFiles%\Google\Chrome\Application\chrome.exe" --app=%APP_URL%
    exit /b 0
)
if exist "%LocalAppData%\Google\Chrome\Application\chrome.exe" (
    start "" "%LocalAppData%\Google\Chrome\Application\chrome.exe" --app=%APP_URL%
    exit /b 0
)

start "" %APP_URL%
exit /b 0
