"""Conector Institucional 100% Cloud para Alpaca Markets (Proyecto Fehu ᚠ).

Ventaja frente a TWS/IB Gateway:
- Opera acciones y ETFs de EE. UU. ($0 comisión) 24/7 por REST API sin instalar
  ni mantener abierto ningún programa de escritorio ni re-autenticar 2FA semanal.
- Soporta Paper Trading gratuito e instantáneo (`https://paper-api.alpaca.markets`)
  y producción real (`https://api.alpaca.markets`).
- Gestiona automáticamente la regla oficial de Alpaca: órdenes `bracket` en lotes
  enteros (`gtc`) y órdenes fraccionadas por monto en USD (`notional`, `time_in_force='day'`)
  para evitar rechazos HTTP 422.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import requests

from bot.config import BotConfig
from bot.yfinance_engine import YFinanceDataEngine

log = logging.getLogger("alpaca")


class AlpacaCloudBroker:
    PAPER_URL = "https://paper-api.alpaca.markets"
    LIVE_URL = "https://api.alpaca.markets"
    DATA_URL = "https://data.alpaca.markets"

    def __init__(self, cfg: BotConfig) -> None:
        self.cfg = cfg
        self.api_key = (getattr(cfg, "alpaca_api_key", "") or "").strip()
        self.api_secret = (getattr(cfg, "alpaca_api_secret", "") or "").strip()
        self.is_paper = bool(getattr(cfg, "alpaca_paper", True)) or not bool(getattr(cfg, "allow_real_trading", False))
        self.base_url = self.PAPER_URL if self.is_paper else self.LIVE_URL

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key and self.api_secret)

    def _headers(self) -> dict[str, str]:
        return {
            "APCA-API-KEY-ID": self.api_key,
            "APCA-API-SECRET-KEY": self.api_secret,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def get_account_status(self, timeout: float = 5.0) -> dict[str, Any]:
        if not self.is_configured:
            return {
                "ok": True,
                "configured": False,
                "mode": "STANDBY_READY",
                "equity_usd": 0.0,
                "cash_usd": 0.0,
                "buying_power_usd": 0.0,
                "note": "Listo para activar: añade ALPACA_API_KEY y ALPACA_API_SECRET en .env (Paper o Live $0 comisión).",
            }
        try:
            resp = requests.get(f"{self.base_url}/v2/account", headers=self._headers(), timeout=timeout)
            resp.raise_for_status()
            d = resp.json()
            return {
                "ok": True,
                "configured": True,
                "mode": "PAPER_CLOUD" if self.is_paper else "LIVE_CLOUD",
                "status": d.get("status", "ACTIVE"),
                "equity_usd": round(float(d.get("equity", 0.0) or 0.0), 2),
                "cash_usd": round(float(d.get("cash", 0.0) or 0.0), 2),
                "buying_power_usd": round(float(d.get("buying_power", 0.0) or 0.0), 2),
                "daytrade_count": int(d.get("daytrade_count", 0) or 0),
                "pattern_day_trader": bool(d.get("pattern_day_trader", False)),
            }
        except Exception as exc:
            return {"ok": False, "configured": True, "mode": "ERROR", "reason": str(exc)}

    def get_positions(self, timeout: float = 5.0) -> list[dict[str, Any]]:
        if not self.is_configured:
            return []
        try:
            resp = requests.get(f"{self.base_url}/v2/positions", headers=self._headers(), timeout=timeout)
            resp.raise_for_status()
            rows = resp.json()
            if not isinstance(rows, list):
                return []
            return [
                {
                    "symbol": r.get("symbol"),
                    "qty": float(r.get("qty", 0.0) or 0.0),
                    "market_value_usd": round(float(r.get("market_value", 0.0) or 0.0), 2),
                    "unrealized_pl_usd": round(float(r.get("unrealized_pl", 0.0) or 0.0), 2),
                    "unrealized_plpc_pct": round(float(r.get("unrealized_plpc", 0.0) or 0.0) * 100.0, 2),
                }
                for r in rows
            ]
        except Exception as exc:
            log.debug("Alpaca positions error: %s", exc)
            return []

    def place_smart_equity_order(
        self,
        symbol: str,
        notional_usd: float,
        entry_ref: float,
        take_profit: float | None = None,
        stop_loss: float | None = None,
        dry_run: bool = False,
        timeout: float = 6.0,
    ) -> dict[str, Any]:
        """Envía orden inteligente en Alpaca:

        - Si `notional_usd >= entry_ref` (alcanza >= 1 acción entera) y hay TP/SL, usa `order_class='bracket'`.
        - Si es ticket fraccional (`< 1 acción`, desde $1 USD), envía orden fraccional `notional` con `time_in_force='day'`.
        """
        sym = symbol.upper()
        if notional_usd < 1.0 or entry_ref <= 0:
            return {"ok": False, "reason": "notional_below_1_usd_minimum"}

        whole_shares = int(notional_usd // entry_ref)
        use_bracket = whole_shares >= 1 and take_profit is not None and stop_loss is not None

        if use_bracket:
            body: dict[str, Any] = {
                "symbol": sym,
                "qty": str(whole_shares),
                "side": "buy",
                "type": "limit",
                "time_in_force": "gtc",
                "limit_price": f"{round(entry_ref * 1.0015, 2):.2f}",
                "order_class": "bracket",
                "take_profit": {"limit_price": f"{round(float(take_profit), 2):.2f}"},
                "stop_loss": {"stop_price": f"{round(float(stop_loss), 2):.2f}"},
            }
        else:
            body = {
                "symbol": sym,
                "notional": f"{round(notional_usd, 2):.2f}",
                "side": "buy",
                "type": "market",
                "time_in_force": "day",
            }

        if dry_run or not self.is_configured:
            return {
                "ok": True,
                "mode": "DRY_RUN" if dry_run else "STANDBY_SIMULATED",
                "order_type": "BRACKET_WHOLE" if use_bracket else "FRACTIONAL_NOTIONAL",
                "payload": body,
            }

        try:
            resp = requests.post(
                f"{self.base_url}/v2/orders",
                headers=self._headers(),
                json=body,
                timeout=timeout,
            )
            resp.raise_for_status()
            res = resp.json()
            return {
                "ok": True,
                "mode": "PAPER_CLOUD" if self.is_paper else "LIVE_CLOUD",
                "order_id": res.get("id"),
                "status": res.get("status"),
                "order_type": "BRACKET_WHOLE" if use_bracket else "FRACTIONAL_NOTIONAL",
            }
        except Exception as exc:
            return {"ok": False, "reason": str(exc)}

    def sweep_cash_to_sgov(self, reserve_usd: float = 50.0, dry_run: bool = True) -> dict[str, Any]:
        """Aparca efectivo ocioso desde $5 USD en SGOV fraccional en Alpaca ($0 comisión)."""
        acct = self.get_account_status()
        cash = float(acct.get("cash_usd", 0.0) or 0.0) if acct.get("configured") else 250.0
        excess = round(max(0.0, cash - reserve_usd), 2)
        if excess < 5.0:
            return {"ok": False, "reason": "insufficient_excess_cash", "cash_usd": cash, "reserve_usd": reserve_usd}

        yf = YFinanceDataEngine(ttl_seconds=180.0)
        df = yf.get_klines("SGOV", interval="1d", limit=5)
        px = float(df["close"].iloc[-1]) if df is not None and not df.empty else 100.40
        return self.place_smart_equity_order("SGOV", notional_usd=excess, entry_ref=px, dry_run=dry_run)
