"""Motor Autónomo de Bolsa de EE. UU. (Alpaca Cloud + Interactive Brokers) para `live-loop` (Proyecto Fehu ᚠ).

Permite que el proceso único 24/7 (`main.py live-loop`) opere de forma 100% autónoma:
- Recarga `.env` en caliente (`load_dotenv(override=True)`) para activar Alpaca o IBKR en el
  mismo instante en que se guardan las credenciales, sin requerir reinicio manual.
- Durante la sesión regular de Wall Street (09:30 - 16:00 ET, lunes a viernes):
  1. Evalúa `SPY, QQQ, NVDA, AAPL, MSFT` con `HybridStrategy` + `QuantEngine` (5 factores) + `VIX`.
  2. Ejecuta órdenes inteligentes en **Alpaca Cloud** (`bracket` en acciones enteras o `notional`
     fraccional desde $5 USD, $0 comisión) y/o **IBKR** (`IBAlgo Adaptive` o fraccionadas).
  3. Ejecuta una vez al día el barrido de efectivo USD excedente hacia Letras del Tesoro (`SGOV`).
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from dotenv import load_dotenv

from bot.alpaca_client import AlpacaCloudBroker
from bot.config import BotConfig
from bot.ibkr_client import IBKRClient
from bot.indicators import atr
from bot.quant_engine import QuantEngine
from bot.regime import classify_market
from bot.risk import RiskManager
from bot.shadow_tracker import ShadowTracker
from bot.strategy import HybridStrategy
from bot.yfinance_engine import YFinanceDataEngine

log = logging.getLogger("auto_equities")


class AutonomousEquitiesEngine:
    def __init__(self, initial_cfg: BotConfig) -> None:
        self.base_cfg = initial_cfg
        self.yf = YFinanceDataEngine(ttl_seconds=60.0)
        self.last_candle_ts: dict[str, datetime] = {}
        self.strategies: dict[str, HybridStrategy] = {}
        self.risks: dict[str, RiskManager] = {}
        self._last_sgov_sweep_day: str = ""

    def _is_admin_paused(self, db_path: str) -> bool:
        if not db_path or not os.path.exists(db_path):
            return False
        try:
            conn = sqlite3.connect(db_path, timeout=3.0)
            try:
                cur = conn.cursor()
                cur.execute("SELECT value_json FROM bot_state WHERE key = 'admin:trading_paused'")
                row = cur.fetchone()
                if row and row[0]:
                    return bool(json.loads(row[0]).get("paused", False))
            finally:
                conn.close()
        except Exception:
            pass
        return False

    def _get_symbol_engines(self, cfg: BotConfig, symbol: str) -> tuple[HybridStrategy, RiskManager]:
        if symbol not in self.strategies:
            eq_cfg = replace(
                cfg,
                symbol=symbol,
                interval=cfg.ibkr_interval or "15m",
                use_btc_macro_filter=False,
                use_multi_timeframe=False,
            )
            self.strategies[symbol] = HybridStrategy(eq_cfg)
            self.risks[symbol] = RiskManager(eq_cfg)
        return self.strategies[symbol], self.risks[symbol]

    def run_cycle(self, telemetry: Any | None = None, now_utc: datetime | None = None) -> dict[str, Any]:
        """Ejecuta un ciclo autónomo de acciones/ETFs si NYSE/NASDAQ está abierto y hay broker activo."""
        try:
            load_dotenv(override=True)
        except Exception:
            pass

        cfg = replace(
            BotConfig.from_env(),
            event_db_path=self.base_cfg.event_db_path,
            log_file=self.base_cfg.log_file,
        )

        alpaca = AlpacaCloudBroker(cfg)
        alpaca_ready = bool(cfg.alpaca_enabled and alpaca.is_configured)
        ibkr_ready = bool(cfg.ibkr_enabled)

        if not alpaca_ready and not ibkr_ready:
            return {"status": "standby_no_equity_broker_enabled"}

        if not IBKRClient.is_market_open(now_utc=now_utc):
            return {"status": "us_market_closed"}

        if self._is_admin_paused(cfg.event_db_path):
            return {"status": "admin_paused"}

        ib_client: IBKRClient | None = None
        if ibkr_ready:
            ib_client = IBKRClient(cfg, yfinance_engine=self.yf)
            ib_client.connect()

        alpaca_positions = {str(p.get("symbol") or "").upper() for p in alpaca.get_positions()} if alpaca_ready else set()
        alpaca_acct = alpaca.get_account_status() if alpaca_ready else {}

        symbols = [
            s.strip().upper()
            for s in (cfg.alpaca_symbols if alpaca_ready else cfg.ibkr_symbols).split(",")
            if s.strip() and s.strip().upper() != "SGOV"
        ]

        actions_taken: list[dict[str, Any]] = []
        for sym in symbols:
            try:
                df = self.yf.get_klines(sym, interval=cfg.ibkr_interval or "15m", limit=260)
                if df is None or len(df) < 60:
                    continue
                closed = df.iloc[:-1].copy()
                row = closed.iloc[-1]
                raw_ct = row["close_time"]
                close_dt = raw_ct.to_pydatetime() if hasattr(raw_ct, "to_pydatetime") else datetime.now(timezone.utc)
                if self.last_candle_ts.get(sym) is not None and close_dt <= self.last_candle_ts[sym]:
                    continue

                strategy, risk = self._get_symbol_engines(cfg, sym)
                signal = strategy.generate(closed, None, macro_df=None, in_position=False)
                self.last_candle_ts[sym] = close_dt
                if signal.action != "buy":
                    continue

                score = QuantEngine.evaluate_setup(sym, closed, is_crypto=False, min_quality=cfg.min_entry_quality)
                if not score.is_buy_authorized:
                    continue

                vol_ok, vol_ratio, _ = risk.validate_volatility_regime(closed)
                if not vol_ok:
                    continue

                close_px = float(row["close"])
                atr_v = float(atr(closed["high"].astype(float), closed["low"].astype(float), closed["close"].astype(float), 14).iloc[-1])
                entry_ref = close_px * (1.0 + cfg.slippage)
                stop = entry_ref - (atr_v * cfg.stop_atr_mult)
                take = entry_ref + (entry_ref - stop) * cfg.take_profit_rr
                if stop <= 0 or take <= entry_ref:
                    continue

                ShadowTracker(cfg.event_db_path).record_signal(
                    symbol=sym,
                    strategy_mode="equities_hybrid",
                    entry_price=entry_ref,
                    stop_price=stop,
                    take_price=take,
                    fee_rate=0.0,
                    note=signal.reason,
                )

                # 1. Ejecución Autónoma en Alpaca Cloud
                if alpaca_ready and sym not in alpaca_positions:
                    cash_avail = float(alpaca_acct.get("cash_usd", 0.0) or 0.0)
                    ticket_usd = min(cash_avail, cfg.ibkr_max_quote_per_trade)
                    if ticket_usd >= 5.0:
                        ord_res = alpaca.place_smart_equity_order(
                            symbol=sym,
                            notional_usd=ticket_usd,
                            entry_ref=entry_ref,
                            take_profit=take,
                            stop_loss=stop,
                            dry_run=False,
                        )
                        if ord_res.get("ok"):
                            alpaca_positions.add(sym)
                            ev = {"symbol": sym, "venue": "alpaca", "notional_usd": ticket_usd, **ord_res}
                            actions_taken.append(ev)
                            if telemetry is not None:
                                telemetry.record("live_alpaca", sym, "alpaca_buy", ev)
                                telemetry.alert(
                                    f"🟢 <b>ALPACA BUY ({sym})</b>\n"
                                    f"Modo: <code>{ord_res.get('mode')}</code> | Tipo: <code>{ord_res.get('order_type')}</code>\n"
                                    f"Ticket: <code>${ticket_usd:.2f} USD</code> @ ref <code>${entry_ref:.2f}</code>",
                                    category="buys",
                                )

                # 2. Ejecución Autónoma en IBKR (si TWS/Gateway está conectado)
                if ib_client is not None and ib_client.is_connected:
                    if ib_client.position_qty(sym) <= 0 and not ib_client.has_open_orders(sym):
                        ib_cash = ib_client.account_cash_usd()
                        ib_budget = min(ib_cash, cfg.ibkr_max_quote_per_trade)
                        ib_qty = ib_client.compute_equity_qty(ib_budget, entry_ref)
                        if ib_qty * entry_ref >= 5.0:
                            ib_ord = ib_client.buy_bracket(sym, ib_qty, entry_ref, take, stop)
                            if ib_ord.get("ok"):
                                ev_ib = {"symbol": sym, "venue": "ibkr", **ib_ord}
                                actions_taken.append(ev_ib)
                                if telemetry is not None:
                                    telemetry.record("live_ibkr", sym, "ibkr_buy", ev_ib)
            except Exception as sym_exc:
                log.warning("Error evaluando activo bursátil %s: %s", sym, sym_exc)

        # Barrido diario de liquidez USD ociosa a Letras del Tesoro (SGOV)
        today_key = (now_utc or datetime.now(timezone.utc)).strftime("%Y-%m-%d")
        if self._last_sgov_sweep_day != today_key:
            self._last_sgov_sweep_day = today_key
            if alpaca_ready:
                try:
                    alpaca.sweep_cash_to_sgov(
                        reserve_usd=max(50.0, cfg.ibkr_max_quote_per_trade * 2.0),
                        dry_run=False,
                    )
                except Exception:
                    pass
            if ib_client is not None and ib_client.is_connected:
                try:
                    ib_client.sweep_idle_cash_to_treasury(dry_run=False)
                except Exception:
                    pass

        if ib_client is not None:
            ib_client.disconnect()

        return {"status": "completed", "actions": actions_taken}
