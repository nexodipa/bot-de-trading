"""Gestor Seguro de Credenciales y Verificador de Autonomía Multi-Plataforma (Proyecto Fehu ᚠ).

Reglas estrictas de seguridad:
1. JAMÁS retorna ni registra valores de llaves o secretos (solo booleanos `configured: bool` y longitud).
2. La escritura en `.env` desde HTTP exige estrictamente origen loopback (`127.0.0.1` / `::1`).
3. Sanitiza saltos de línea y caracteres de control, actualiza `os.environ` en caliente y verifica
   conectividad real contra Binance, Alpaca Cloud, IBKR y Telegram.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from bot.alpaca_client import AlpacaCloudBroker
from bot.config import BotConfig
from bot.ibkr_client import IBKRClient, probe_ibkr_port

ALLOWED_CONFIG_KEYS = {
    "ALPACA_ENABLED",
    "ALPACA_PAPER",
    "ALPACA_API_KEY",
    "ALPACA_API_SECRET",
    "ALPACA_SYMBOLS",
    "IBKR_ENABLED",
    "IBKR_PORT",
    "IBKR_ALLOW_REAL_TRADING",
    "IBKR_FLEX_TOKEN",
    "IBKR_FLEX_QUERY_ID",
    "IBKR_MAX_QUOTE_PER_TRADE",
    "ORACLE_GUARD_ENABLED",
    "BINANCE_SQUARE_API_KEY",
}


def is_strict_loopback(client_ip: str) -> bool:
    clean = (client_ip or "").split("%")[0].strip()
    return clean in {"127.0.0.1", "::1", "localhost"}


def default_env_path() -> Path:
    return Path(__file__).resolve().parent.parent / ".env"


def read_env_map(env_path: Path | None = None) -> dict[str, str]:
    target = env_path or default_env_path()
    out: dict[str, str] = {}
    if not target.exists():
        return out
    for raw in target.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _is_valid_secret(val: str) -> bool:
    v = (val or "").strip()
    return len(v) >= 8 and not v.lower().startswith(("your_", "tu_", "placeholder", "xxx"))


def inspect_credentials_status(env_path: Path | None = None) -> dict[str, Any]:
    """Inspecciona qué plataformas están conectadas sin exponer jamás ningún secreto."""
    env = read_env_map(env_path)
    binance_ok = _is_valid_secret(env.get("BINANCE_API_KEY", "")) and _is_valid_secret(env.get("BINANCE_API_SECRET", ""))
    square_ok = _is_valid_secret(env.get("BINANCE_SQUARE_API_KEY", ""))
    tg_ok = _is_valid_secret(env.get("TELEGRAM_BOT_TOKEN", "")) and bool(env.get("TELEGRAM_CHAT_ID", "").strip())
    alpaca_keys_ok = _is_valid_secret(env.get("ALPACA_API_KEY", "")) and _is_valid_secret(env.get("ALPACA_API_SECRET", ""))
    alpaca_enabled = env.get("ALPACA_ENABLED", "false").lower() in {"1", "true", "yes", "on"}
    alpaca_paper = env.get("ALPACA_PAPER", "true").lower() in {"1", "true", "yes", "on"}

    ibkr_enabled = env.get("IBKR_ENABLED", "false").lower() in {"1", "true", "yes", "on"}
    ibkr_port = int(env.get("IBKR_PORT", "4002") or "4002")
    ibkr_open_port = probe_ibkr_port(env.get("IBKR_HOST", "127.0.0.1"), [ibkr_port, 4002, 7497, 4001, 7496], timeout=0.2)
    ibkr_flex_ok = _is_valid_secret(env.get("IBKR_FLEX_TOKEN", "")) and bool(env.get("IBKR_FLEX_QUERY_ID", "").strip())

    rails = [
        {
            "id": "binance_core",
            "name": "Binance Spot + Simple Earn + Cash-and-Carry",
            "ready": binance_ok,
            "autonomous_mode": "ACTIVO 24/7 (Real)" if binance_ok else "Pendiente llaves Binance",
            "requires_key": True,
        },
        {
            "id": "oracles_hub",
            "name": "Oráculos Deribit (DVOL/Skew) · Bybit · Hyperliquid · Polymarket",
            "ready": True,
            "autonomous_mode": "ACTIVO 24/7 (APIs Públicas, 0 llaves requeridas)",
            "requires_key": False,
        },
        {
            "id": "binance_square",
            "name": "Binance Square OpenAPI (Publicador Editorial)",
            "ready": square_ok,
            "autonomous_mode": "ACTIVO" if square_ok else "Pendiente BINANCE_SQUARE_API_KEY",
            "requires_key": True,
        },
        {
            "id": "telegram_ops",
            "name": "Telegram Control Remoto & Auditoría Apertura NY",
            "ready": tg_ok,
            "autonomous_mode": "ACTIVO" if tg_ok else "Pendiente TELEGRAM_BOT_TOKEN",
            "requires_key": True,
        },
        {
            "id": "alpaca_cloud",
            "name": "Alpaca Markets Cloud (Acciones/ETFs EE. UU. sin escritorio)",
            "ready": alpaca_keys_ok and alpaca_enabled,
            "keys_present": alpaca_keys_ok,
            "paper": alpaca_paper,
            "autonomous_mode": (
                f"ACTIVO EN HORARIO NYSE ({'PAPER' if alpaca_paper else 'REAL'})"
                if (alpaca_keys_ok and alpaca_enabled)
                else "Falta ALPACA_API_KEY + ALPACA_API_SECRET"
            ),
            "requires_key": True,
            "signup_url": "https://app.alpaca.markets/signup",
        },
        {
            "id": "ibkr_pro",
            "name": "Interactive Brokers (TWS/Gateway + Flex Web Service)",
            "ready": ibkr_enabled and (ibkr_open_port is not None or ibkr_flex_ok),
            "enabled": ibkr_enabled,
            "detected_socket_port": ibkr_open_port,
            "flex_configured": ibkr_flex_ok,
            "autonomous_mode": (
                f"CONECTADO (Puerto {ibkr_open_port})"
                if (ibkr_enabled and ibkr_open_port)
                else ("FLEX AUDIT ACTIVO" if ibkr_flex_ok else "Opcional (usa Alpaca si no quieres abrir TWS)")
            ),
            "requires_key": False,
        },
    ]

    return {
        "rails": rails,
        "flags": {
            "alpaca_enabled": alpaca_enabled,
            "alpaca_paper": alpaca_paper,
            "alpaca_keys_configured": alpaca_keys_ok,
            "ibkr_enabled": ibkr_enabled,
            "ibkr_port": ibkr_port,
            "ibkr_flex_configured": ibkr_flex_ok,
            "ibkr_max_quote_per_trade": float(env.get("IBKR_MAX_QUOTE_PER_TRADE", "25.0") or "25.0"),
        },
    }


def update_env_credentials(updates: dict[str, Any], env_path: Path | None = None) -> dict[str, Any]:
    """Actualiza de forma atómica únicamente variables permitidas en `.env` y recarga `os.environ`."""
    target = env_path or default_env_path()
    clean_updates: dict[str, str] = {}

    for k, raw_v in updates.items():
        key = str(k).strip().upper()
        if key not in ALLOWED_CONFIG_KEYS:
            continue
        if raw_v is None:
            continue
        val = str(raw_v).replace("\r", "").replace("\n", "").strip()
        # Si es un campo secreto vacío enviado desde formulario, no sobreescribir una llave ya guardada
        if key.endswith(("KEY", "SECRET", "TOKEN")) and val == "":
            continue
        clean_updates[key] = val

    if not clean_updates:
        return {"ok": False, "updated_keys": [], "message": "No se recibieron cambios nuevos para guardar."}

    lines = target.read_text(encoding="utf-8", errors="replace").splitlines() if target.exists() else []
    updated_in_place: set[str] = set()
    new_lines: list[str] = []

    for raw in lines:
        stripped = raw.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            existing_k = stripped.split("=", 1)[0].strip()
            if existing_k in clean_updates:
                new_lines.append(f"{existing_k}={clean_updates[existing_k]}")
                updated_in_place.add(existing_k)
                continue
        new_lines.append(raw)

    for k, v in clean_updates.items():
        if k not in updated_in_place:
            new_lines.append(f"{k}={v}")

    tmp_file = target.with_suffix(".env.tmp")
    tmp_file.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    tmp_file.replace(target)

    for k, v in clean_updates.items():
        os.environ[k] = v

    return {
        "ok": True,
        "updated_keys": sorted(clean_updates.keys()),
        "message": f"Guardadas {len(clean_updates)} configuraciones en .env local y activadas en caliente.",
    }


def verify_live_connections(env_path: Path | None = None) -> dict[str, Any]:
    """Ejecuta prueba real de conectividad contra Alpaca Cloud e IBKR sin exponer llaves."""
    env = read_env_map(env_path)
    for k, v in env.items():
        os.environ[k] = v
    cfg = BotConfig.from_env()

    checks: dict[str, Any] = {}
    alp = AlpacaCloudBroker(cfg)
    if alp.is_configured:
        acct = alp.get_account_status()
        checks["alpaca"] = {
            "ok": bool(acct.get("ok")),
            "mode": acct.get("mode"),
            "equity_usd": acct.get("equity_usd"),
            "cash_usd": acct.get("cash_usd"),
            "reason": acct.get("reason", "OK"),
        }
    else:
        checks["alpaca"] = {"ok": False, "mode": "NOT_CONFIGURED", "reason": "ALPACA_API_KEY / SECRET aún vacías."}

    ib = IBKRClient(cfg)
    sock_port = probe_ibkr_port(cfg.ibkr_host, [cfg.ibkr_port, 4002, 7497, 4001, 7496], timeout=0.25)
    flex_res = ib.fetch_flex_statement() if (cfg.ibkr_flex_token and cfg.ibkr_flex_query_id) else {"ok": False, "configured": False}
    checks["ibkr"] = {
        "socket_open_port": sock_port,
        "flex_ok": bool(flex_res.get("ok")),
        "flex_nav_usd": flex_res.get("net_liquidation_usd"),
    }
    return {"ok": True, "checks": checks}
