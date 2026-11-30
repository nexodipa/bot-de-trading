@echo off
chcp 65001 >nul
title Proyecto Fehu - Conexion Segura de Llaves
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\setup_credentials.ps1"
