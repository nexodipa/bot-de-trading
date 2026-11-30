<#
.SYNOPSIS
    Proyecto Fehu (ᚠ) - Asistente Seguro de Conexión de Llaves (.env Local).
    La escritura en pantalla está OCULTA (AsSecureString) para no filtrar llaves en consola ni historial.
#>
$ErrorActionPreference = "Stop"
$RepoDir = Split-Path -Parent $PSScriptRoot
$PythonExe = Join-Path $RepoDir "venv\Scripts\python.exe"

function Read-HiddenPlainText {
    param([string]$PromptText)
    $sec = Read-Host -Prompt $PromptText -AsSecureString
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
    try {
        return [Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr)
    } finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    }
}

Write-Host ""
Write-Host "================================================================" -ForegroundColor Yellow
Write-Host "   PROYECTO FEHU - CONEXION SEGURA DE LLAVES PARA AUTONOMIA 24/7" -ForegroundColor Yellow
Write-Host "   (Tu escritura estara OCULTA y se guardara directo en .env)" -ForegroundColor Gray
Write-Host "================================================================" -ForegroundColor Yellow
Write-Host ""
Write-Host "[ESTADO ACTUAL] Binance Spot + Earn + Square + Telegram + Oraculos Deribit: YA CONECTADOS." -ForegroundColor Green
Write-Host ""

# 1. Alpaca Markets Cloud (Bolsa EE. UU. sin escritorio)
Write-Host "--- [1] ALPACA MARKETS CLOUD (Bolsa y ETFs EE. UU. $0 comision, sin abrir programas) ---" -ForegroundColor Cyan
Write-Host "Si aun no tienes llaves gratuitas (Paper o Real), crealas en 1 minuto en: https://app.alpaca.markets" -ForegroundColor Gray
$setupAlpaca = Read-Host "¿Deseas configurar llaves de Alpaca Markets ahora? (S/N)"

$updates = @{}
if ($setupAlpaca -match "^[sSyY]") {
    $ak = Read-HiddenPlainText "Pega tu ALPACA_API_KEY (escritura oculta)"
    $as = Read-HiddenPlainText "Pega tu ALPACA_API_SECRET (escritura oculta)"
    $modeInput = Read-Host "¿Modo Paper Trading de prueba (P) o Dinero Real Live (R)? [Por defecto: P]"
    $isPaper = if ($modeInput -match "^[rRlL]") { "false" } else { "true" }
    if ($ak -and $as) {
        $updates["ALPACA_API_KEY"] = $ak
        $updates["ALPACA_API_SECRET"] = $as
        $updates["ALPACA_ENABLED"] = "true"
        $updates["ALPACA_PAPER"] = $isPaper
    }
}

Write-Host ""
Write-Host "--- [2] INTERACTIVE BROKERS (Opcional: TWS/IB Gateway o Flex Token contable) ---" -ForegroundColor Cyan
$setupIbkr = Read-Host "¿Deseas activar IBKR o agregar IBKR Flex Token? (S/N)"
if ($setupIbkr -match "^[sSyY]") {
    $updates["IBKR_ENABLED"] = "true"
    $portIn = Read-Host "Puerto IBKR (4002=Gateway Paper, 7497=TWS Paper, 4001=Gateway Live, 7496=TWS Live) [Enter=4002]"
    if ($portIn) { $updates["IBKR_PORT"] = $portIn.Trim() }
    $flexTok = Read-HiddenPlainText "Opcional - Pega IBKR_FLEX_TOKEN (o presiona Enter para omitir)"
    if ($flexTok) {
        $flexQid = Read-Host "Ingresa tu IBKR_FLEX_QUERY_ID numerico"
        $updates["IBKR_FLEX_TOKEN"] = $flexTok
        if ($flexQid) { $updates["IBKR_FLEX_QUERY_ID"] = $flexQid.Trim() }
    }
}

if ($updates.Count -gt 0) {
    $jsonPayload = $updates | ConvertTo-Json -Compress
    $env:FEHU_TMP_UPDATES = $jsonPayload
    try {
        & $PythonExe -c "import json, os; from bot.credentials_manager import update_env_credentials, verify_live_connections; r = update_env_credentials(json.loads(os.environ['FEHU_TMP_UPDATES'])); print('\n' + r['message']); v = verify_live_connections(); print('Verificacion en vivo:', json.dumps(v['checks'], indent=2))"
    } finally {
        Remove-Item Env:\FEHU_TMP_UPDATES -ErrorAction SilentlyContinue
    }
    Write-Host ""
    Write-Host "Listo: El proceso live-loop detecta estos cambios automaticamente en su proximo ciclo." -ForegroundColor Green
} else {
    Write-Host ""
    Write-Host "No se ingresaron llaves nuevas. Puedes volver a abrir este asistente o usar la pestaña 'Llaves & Autonomia' en http://127.0.0.1:8770/fehu" -ForegroundColor Yellow
}
Write-Host ""
Read-Host "Presiona Enter para cerrar"
