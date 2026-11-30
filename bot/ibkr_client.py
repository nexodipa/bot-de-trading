"""Cliente de Interactive Brokers con Multi-Puerto y Standby Fiduciario (ArcaFid Quantitative).

Conecta con IB Gateway o TWS via ib_async (fork mantenido de ib_insync).
Incluye sondeo rapido no bloqueante de puertos (7497, 7496, 4002, 4001).
Cuando TWS o IB Gateway estan cerrados, transiciona de forma determinista y sin
errores al Modo Fiduciary Standby (STANDBY_YFINANCE), sirviendo cotizaciones y
velas en tiempo real a traves de YFinanceDataEngine.

Requisitos de Puertos:
- Gateway Paper: 4002
- TWS Paper: 7497
- Gateway Live: 4001 (exige IBKR_ALLOW_REAL_TRADING=true)
- TWS Live: 7496 (exige IBKR_ALLOW_REAL_TRADING=true)
"""

from __future__ import annotations

import logging
import socket
import time
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Any, Sequence

import pandas as pd

from bot.config import BotConfig
from bot.yfinance_engine import YFinanceDataEngine

log = logging.getLogger("ibkr")

PAPER_PORTS = {7497, 4002}
LIVE_PORTS = {7496, 4001}
ALL_STANDARD_PORTS = [7497, 7496, 4002, 4001]

# Mapeo de intervalos del bot a barSize de IB
BAR_SIZES = {
    "1m": "1 min",
    "5m": "5 mins",
    "15m": "15 mins",
    "30m": "30 mins",
    "1h": "1 hour",
    "4h": "4 hours",
    "1d": "1 day",
}

INTERVAL_SECONDS = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "4h": 14400,
    "1d": 86400,
}


def _import_ib():
    """Importa ib_async con fallback a ib_insync o None si no esta instalado."""
    try:
        import ib_async as ibmod  # type: ignore
        return ibmod
    except ImportError:
        pass
    try:
        import ib_insync as ibmod  # type: ignore
        return ibmod
    except ImportError:
        return None


def probe_ibkr_port(host: str, candidate_ports: Sequence[int], timeout: float = 0.25) -> int | None:
    """Sondea puertos TCP de forma no bloqueante y retorna el primer puerto abierto."""
    for port in candidate_ports:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            res = s.connect_ex((host, port))
            if res == 0:
                return port
        except Exception:
            pass
        finally:
            try:
                s.close()
            except Exception:
                pass
    return None


class IBKRClient:
    """Conector institucional de IBKR con auto-probing y Fiduciary Standby Mode."""

    def __init__(
        self,
        cfg: BotConfig,
        yfinance_engine: YFinanceDataEngine | None = None,
    ) -> None:
        self.cfg = cfg
        self._ibmod = _import_ib()
        self.ib = self._ibmod.IB() if self._ibmod is not None else None

        self.yfinance_engine = yfinance_engine or YFinanceDataEngine(ttl_seconds=60.0)

        self.status: str = "STANDBY_YFINANCE"
        self.is_connected: bool = False
        self.connected_port: int | None = None
        self.active_provider: str = "yfinance"
        self.is_paper: bool = self.cfg.ibkr_port in PAPER_PORTS

    # ------------------------------------------------------------------
    # Deteccion y Conexion
    # ------------------------------------------------------------------
    def get_candidate_ports(self) -> list[int]:
        """Calcula los puertos candidatos respetando las politicas de seguridad."""
        configured = self.cfg.ibkr_port
        if self.cfg.ibkr_allow_real_trading:
            order = [configured, 4002, 7497, 4001, 7496]
        else:
            order = [configured, 4002, 7497]

        # Eliminar duplicados preservando el orden
        seen = set()
        candidates = []
        for p in order:
            if p not in seen:
                seen.add(p)
                candidates.append(p)
        return candidates

    def check_connection(self) -> tuple[bool, int | None]:
        """Verifica el estado del conector o sondea puertos para autoconectar."""
        if self.ib is not None and self.ib.isConnected():
            self.status = "CONNECTED"
            self.is_connected = True
            self.active_provider = "ib_async"
            return True, self.connected_port

        if self.ib is None:
            self.status = "STANDBY_YFINANCE"
            self.is_connected = False
            self.connected_port = None
            self.active_provider = "yfinance"
            return False, None

        candidates = self.get_candidate_ports()
        open_port = probe_ibkr_port(self.cfg.ibkr_host, candidates, timeout=0.25)

        if open_port is None:
            self.status = "STANDBY_YFINANCE"
            self.is_connected = False
            self.connected_port = None
            self.active_provider = "yfinance"
            return False, None

        try:
            self.ib.connect(
                self.cfg.ibkr_host,
                open_port,
                clientId=self.cfg.ibkr_client_id,
                timeout=4,
            )
            if self.cfg.ibkr_use_delayed_data:
                self.ib.reqMarketDataType(3)

            self.connected_port = open_port
            self.is_paper = open_port in PAPER_PORTS
            self.is_connected = True
            self.status = "CONNECTED"
            self.active_provider = "ib_async"
            log.info(
                "IBKR conectado exitosamente en %s:%s (modo %s).",
                self.cfg.ibkr_host,
                open_port,
                "PAPER" if self.is_paper else "REAL",
            )
            return True, open_port
        except Exception as exc:
            log.warning(
                "Error en handshake IBKR en puerto %s: %s. Conmutando a STANDBY_YFINANCE.",
                open_port,
                exc,
            )
            self.status = "STANDBY_YFINANCE"
            self.is_connected = False
            self.connected_port = None
            self.active_provider = "yfinance"
            return False, None

    def connect(self) -> None:
        """Intenta conectar a IBKR; si no hay software disponible, activa Standby sin crashear."""
        success, port = self.check_connection()
        if not success:
            log.info(
                "IBKR desktop cerrado/no disponible. Modo Fiduciary Standby activo (STANDBY_YFINANCE) via yfinance."
            )

    def disconnect(self) -> None:
        try:
            if self.ib is not None and self.ib.isConnected():
                self.ib.disconnect()
        except Exception:
            pass
        finally:
            self.is_connected = False
            self.status = "STANDBY_YFINANCE"
            self.active_provider = "yfinance"

    def _stock(self, symbol: str):
        if self._ibmod is not None:
            return self._ibmod.Stock(symbol.upper(), "SMART", "USD")
        return None

    # ------------------------------------------------------------------
    # Datos de Mercado (Dual Feed: ib_async + yfinance)
    # ------------------------------------------------------------------
    def get_klines(self, symbol: str, interval: str, limit: int = 500) -> pd.DataFrame:
        """Descarga velas dinamicas validadas (IBKR nativo o yfinance Standby)."""
        # Si esta conectado a IBKR nativo, intentar obtener barras
        if self.is_connected and self.ib is not None and self.ib.isConnected():
            try:
                bar_size = BAR_SIZES.get(interval)
                seconds = INTERVAL_SECONDS.get(interval)
                if bar_size and seconds:
                    total_seconds = seconds * max(limit, 50)
                    if interval == "1d":
                        duration = f"{max(limit + 10, 60)} D"
                    else:
                        days = max(1, int(total_seconds * 3 / 86400) + 1)
                        duration = f"{min(days, 360)} D"

                    bars = self.ib.reqHistoricalData(
                        self._stock(symbol),
                        endDateTime="",
                        durationStr=duration,
                        barSizeSetting=bar_size,
                        whatToShow="TRADES",
                        useRTH=True,
                        formatDate=2,  # UTC
                    )
                    if bars:
                        df = self._ibmod.util.df(bars)
                        df = df.rename(columns={"date": "open_time"})
                        df["open_time"] = pd.to_datetime(df["open_time"], utc=True)
                        df["close_time"] = df["open_time"] + pd.Timedelta(seconds=seconds - 1)
                        for c in ("open", "high", "low", "close", "volume"):
                            df[c] = pd.to_numeric(df[c], errors="coerce")
                        df = df.dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)
                        return df[["open_time", "open", "high", "low", "close", "volume", "close_time"]].tail(
                            limit
                        ).reset_index(drop=True)
            except Exception as exc:
                log.warning(
                    "Fallo al solicitar velas a IBKR para %s (%s): %s. Derivando a yfinance.",
                    symbol,
                    interval,
                    exc,
                )

        # Standby fiduciario transparente via yfinance
        return self.yfinance_engine.get_klines(symbol, interval=interval, limit=limit)

    def get_bars(self, symbol: str, interval: str = "15m") -> pd.DataFrame:
        """Alias fiduciario segun contrato de interfaz."""
        return self.get_klines(symbol, interval=interval)

    # ------------------------------------------------------------------
    # Cuenta y Posiciones
    # ------------------------------------------------------------------
    def account_cash_usd(self) -> float:
        """Retorna el efectivo disponible en USD (IBKR real o Standby)."""
        if self.is_connected and self.ib is not None and self.ib.isConnected():
            for row in self.ib.accountValues():
                if row.tag == "TotalCashValue" and row.currency == "USD":
                    try:
                        return float(row.value)
                    except (TypeError, ValueError):
                        return 0.0
        return float(getattr(self.cfg, "ibkr_standby_cash", 10000.0))

    def net_liquidation(self) -> float:
        """Retorna el valor neto de liquidacion en USD (IBKR real o Standby)."""
        if self.is_connected and self.ib is not None and self.ib.isConnected():
            for row in self.ib.accountValues():
                if row.tag == "NetLiquidation" and row.currency == "USD":
                    try:
                        return float(row.value)
                    except (TypeError, ValueError):
                        return 0.0
        return float(getattr(self.cfg, "ibkr_standby_cash", 10000.0))

    def buying_power(self) -> float:
        """Poder de compra disponible en USD."""
        if self.is_connected and self.ib is not None and self.ib.isConnected():
            for row in self.ib.accountValues():
                if row.tag == "BuyingPower" and row.currency == "USD":
                    try:
                        return float(row.value)
                    except (TypeError, ValueError):
                        return 0.0
        return self.account_cash_usd() * 2.0

    def get_account_summary(self) -> dict[str, float]:
        """Resumen financiero fiduciario de la cuenta IBKR."""
        return {
            "net_liquidation": round(self.net_liquidation(), 2),
            "total_cash": round(self.account_cash_usd(), 2),
            "buying_power": round(self.buying_power(), 2),
        }

    def position_qty(self, symbol: str) -> float:
        if self.is_connected and self.ib is not None and self.ib.isConnected():
            for pos in self.ib.positions():
                if pos.contract.symbol.upper() == symbol.upper():
                    return float(pos.position)
        return 0.0

    def has_open_orders(self, symbol: str) -> bool:
        if self.is_connected and self.ib is not None and self.ib.isConnected():
            for trade in self.ib.openTrades():
                if trade.contract.symbol.upper() == symbol.upper():
                    return True
        return False

    # ------------------------------------------------------------------
    # Ejecucion de Ordenes (Fraccionales + IBAlgo Adaptive + Opciones + Micro-Futuros)
    # ------------------------------------------------------------------
    def compute_equity_qty(self, budget_usd: float, price: float) -> float:
        """Calcula cantidad óptima soportando acciones fraccionadas o enteras según configuración."""
        if budget_usd <= 0 or price <= 0:
            return 0.0
        raw = budget_usd / price
        if getattr(self.cfg, "ibkr_fractional_enabled", True):
            return round(max(raw, 0.0), 4)
        return float(int(raw))

    def _apply_adaptive_algo(self, order: Any, qty: float, priority: str = "Normal") -> bool:
        """Aplica IBAlgo Adaptive (búsqueda de liquidez en Midprice) solo en lotes enteros.

        Regla real de IBKR: las órdenes fraccionadas rechazan `algoStrategy='Adaptive'` (Error 10288).
        """
        is_fractional = abs(qty - round(qty)) > 1e-6
        if is_fractional or not getattr(self.cfg, "ibkr_use_adaptive_algo", True) or self._ibmod is None:
            return False
        tag_cls = getattr(self._ibmod, "TagValue", None)
        if tag_cls is None:
            return False
        order.algoStrategy = "Adaptive"
        order.algoParams = [tag_cls("adaptivePriority", priority)]
        return True

    def buy_bracket(
        self,
        symbol: str,
        qty: float,
        entry_ref: float,
        take_profit: float,
        stop_loss: float,
    ) -> dict[str, Any]:
        """Compra con bracket: soporta acciones fraccionadas e IBAlgo Adaptive en lotes enteros."""
        if qty <= 0:
            return {"ok": False, "reason": "qty_zero"}

        is_fractional = abs(qty - round(qty)) > 1e-6
        clean_qty: float | int = round(float(qty), 4) if is_fractional else int(round(qty))
        limit_price = round(entry_ref * 1.002, 2)
        adaptive_applied = False

        # Si esta conectado en vivo a TWS/Gateway
        if self.is_connected and self.ib is not None and self.ib.isConnected():
            try:
                bracket = self.ib.bracketOrder(
                    "BUY",
                    clean_qty,
                    limitPrice=limit_price,
                    takeProfitPrice=round(take_profit, 2),
                    stopLossPrice=round(stop_loss, 2),
                )
                adaptive_applied = self._apply_adaptive_algo(bracket[0], float(clean_qty))
                contract = self._stock(symbol)
                self.ib.qualifyContracts(contract)
                trades = [self.ib.placeOrder(contract, order) for order in bracket]
                parent = trades[0]
                self.ib.sleep(2)
                return {
                    "ok": True,
                    "order_id": parent.order.orderId,
                    "status": parent.orderStatus.status,
                    "limit_price": limit_price,
                    "qty": clean_qty,
                    "fractional": is_fractional,
                    "ib_algo": "Adaptive" if adaptive_applied else "Standard",
                    "provider": "ib_async",
                }
            except Exception as exc:
                log.warning("Fallo al enviar bracket a IBKR: %s. Pasando a Standby simulado.", exc)

        # Fiduciary Standby Order (simulada fiduciariamente sin crashear)
        would_use_adaptive = (not is_fractional) and bool(getattr(self.cfg, "ibkr_use_adaptive_algo", True))
        return {
            "ok": True,
            "order_id": f"STANDBY_{symbol.upper()}_{int(time.time())}",
            "status": "standby_simulated",
            "limit_price": limit_price,
            "take_profit": round(take_profit, 2),
            "stop_loss": round(stop_loss, 2),
            "qty": clean_qty,
            "fractional": is_fractional,
            "ib_algo": "Adaptive" if would_use_adaptive else "Standard_Fractional",
            "provider": "yfinance",
            "note": "IBKR Desktop cerrado; orden simulada fiduciariamente con cotizaciones yfinance.",
        }

    def market_sell(self, symbol: str, qty: float) -> dict[str, Any]:
        if qty <= 0:
            return {"ok": False, "reason": "qty_zero"}

        if self.is_connected and self.ib is not None and self.ib.isConnected():
            try:
                contract = self._stock(symbol)
                self.ib.qualifyContracts(contract)
                order = self._ibmod.MarketOrder("SELL", qty)
                trade = self.ib.placeOrder(contract, order)
                self.ib.sleep(2)
                return {
                    "ok": True,
                    "status": trade.orderStatus.status,
                    "order_id": trade.order.orderId,
                    "provider": "ib_async",
                }
            except Exception as exc:
                log.warning("Fallo al enviar market sell a IBKR: %s", exc)

        return {
            "ok": True,
            "status": "standby_simulated",
            "order_id": f"STANDBY_SELL_{symbol.upper()}_{int(time.time())}",
            "qty": qty,
            "provider": "yfinance",
            "note": "IBKR Desktop cerrado; venta simulada fiduciariamente.",
        }

    # ------------------------------------------------------------------
    # Control de bucle y Horarios
    # ------------------------------------------------------------------
    def sleep(self, seconds: float) -> None:
        """Pausa fiduciaria respetando el bucle de eventos de ib_async si esta presente."""
        if self.ib is not None:
            try:
                self.ib.sleep(seconds)
                return
            except Exception:
                pass
        time.sleep(seconds)

    @staticmethod
    def is_market_open(now_utc: datetime | None = None) -> bool:
        """Determina si la sesion regular de Wall Street (NYSE/NASDAQ) esta abierta."""
        try:
            from zoneinfo import ZoneInfo
            ny = (now_utc or datetime.now(timezone.utc)).astimezone(
                ZoneInfo("America/New_York")
            )
        except Exception:
            # Fallback sin tzdata: aproximar NY = UTC-5 (ignora DST)
            ny = (now_utc or datetime.now(timezone.utc)) - timedelta(hours=5)
        if ny.weekday() >= 5:  # Sabado/Domingo
            return False
        open_t, close_t = dtime(9, 30), dtime(16, 0)
        return open_t <= ny.time() < close_t

    # ------------------------------------------------------------------
    # Artefactos Institucionales IBKR: SGOV Sweep, Wheel Opciones, Micro-Futuros y Flex API
    # ------------------------------------------------------------------
    def sweep_idle_cash_to_treasury(self, dry_run: bool = True) -> dict[str, Any]:
        """Aparca el efectivo USD ocioso en Letras del Tesoro (SGOV / BIL) para rendir ~4.5% USD.

        En IBKR, los primeros $10,000 USD en efectivo suelto no reciben tasa completa,
        pero mantener SGOV genera rendimiento mensual en USD y sirve como colateral de margen.
        """
        etf = str(getattr(self.cfg, "ibkr_treasury_sweep_etf", "SGOV") or "SGOV").upper()
        reserve_usd = max(
            float(getattr(self.cfg, "ibkr_treasury_min_cash_usd", 100.0)),
            float(getattr(self.cfg, "ibkr_max_quote_per_trade", 25.0)) * 2.0,
        )
        cash_usd = self.account_cash_usd()
        investable_usd = round(max(0.0, cash_usd - reserve_usd), 2)

        df = self.get_klines(etf, interval="1d", limit=10)
        etf_price = float(df["close"].iloc[-1]) if df is not None and not df.empty else 100.40
        qty = self.compute_equity_qty(investable_usd, etf_price)
        est_annual_yield_pct = 4.65

        if investable_usd < 25.0 or qty <= 0:
            return {
                "ok": False,
                "etf": etf,
                "reason": "insufficient_excess_usd_above_reserve",
                "cash_usd": round(cash_usd, 2),
                "reserve_usd": round(reserve_usd, 2),
            }

        if not dry_run and self.is_connected and self.ib is not None and self.ib.isConnected():
            try:
                is_frac = abs(qty - round(qty)) > 1e-6
                clean_q: float | int = round(qty, 4) if is_frac else int(round(qty))
                contract = self._stock(etf)
                self.ib.qualifyContracts(contract)
                order = self._ibmod.LimitOrder("BUY", clean_q, round(etf_price * 1.0005, 2))
                self._apply_adaptive_algo(order, float(clean_q), priority="Patient")
                trade = self.ib.placeOrder(contract, order)
                self.ib.sleep(1.5)
                return {
                    "ok": True,
                    "mode": "LIVE_IBKR",
                    "etf": etf,
                    "qty": clean_q,
                    "price_ref": round(etf_price, 2),
                    "allocated_usd": round(float(clean_q) * etf_price, 2),
                    "est_apy_pct": est_annual_yield_pct,
                    "order_id": trade.order.orderId,
                }
            except Exception as exc:
                return {"ok": False, "etf": etf, "reason": str(exc)}

        return {
            "ok": True,
            "mode": "DRY_RUN_STANDBY" if dry_run else "STANDBY_SIMULATED",
            "etf": etf,
            "qty": qty,
            "price_ref": round(etf_price, 2),
            "allocated_usd": round(qty * etf_price, 2),
            "reserve_kept_usd": round(reserve_usd, 2),
            "est_apy_pct": est_annual_yield_pct,
        }

    def evaluate_wheel_candidates(self, symbols: Sequence[str] | None = None, dte_target: int = 30) -> list[dict[str, Any]]:
        """Calcula candidatos para estrategia 'The Wheel' (Cash-Secured Put / Covered Call ~18 Delta)."""
        import math

        tickers = list(symbols or ["SPY", "QQQ", "AAPL", "NVDA"])
        results: list[dict[str, Any]] = []
        for sym in tickers:
            try:
                df = self.get_klines(sym, interval="1d", limit=45)
                if df is None or len(df) < 22:
                    continue
                closes = df["close"].astype(float)
                spot = float(closes.iloc[-1])
                log_ret = closes.pct_change().dropna()
                hv_annual = float(log_ret.std() * math.sqrt(252)) if len(log_ret) > 5 else 0.25
                iv_proxy = max(hv_annual * 1.12, 0.14)  # Prima de riesgo de varianza típica sobre HV20
                sigma_period = iv_proxy * math.sqrt(dte_target / 365.0)

                # ~18 Delta OTM equivale aprox a ~0.92 desviaciones estándar a 30 DTE
                put_strike = round(spot * (1.0 - 0.92 * sigma_period), 0 if spot > 50 else 1)
                call_strike = round(spot * (1.0 + 0.92 * sigma_period), 0 if spot > 50 else 1)
                est_put_premium = round(spot * sigma_period * 0.145, 2)
                collateral_1_contract = round(put_strike * 100.0, 2)
                annualized_yield_pct = (
                    round((est_put_premium / put_strike) * (365.0 / dte_target) * 100.0, 2)
                    if put_strike > 0
                    else 0.0
                )
                held_shares = self.position_qty(sym)
                recommended_leg = "COVERED_CALL" if held_shares >= 100 else "CASH_SECURED_PUT"

                results.append(
                    {
                        "symbol": sym.upper(),
                        "spot": round(spot, 2),
                        "iv_est_pct": round(iv_proxy * 100.0, 1),
                        "dte": dte_target,
                        "recommended_leg": recommended_leg,
                        "csp_strike_18d": put_strike,
                        "cc_strike_18d": call_strike,
                        "est_premium_per_share": est_put_premium,
                        "contract_collateral_usd": collateral_1_contract,
                        "annualized_premium_yield_pct": annualized_yield_pct,
                    }
                )
            except Exception as exc:
                log.debug("Wheel scan omitido para %s: %s", sym, exc)
        results.sort(key=lambda r: r["annualized_premium_yield_pct"], reverse=True)
        return results

    @staticmethod
    def build_micro_future_spec(root_symbol: str = "MES", now_utc: datetime | None = None) -> dict[str, Any]:
        """Construye especificación estandarizada para Micro-Futuros CME/COMEX/NYMEX (23h/5d, sin regla PDT)."""
        specs = {
            "MES": {"name": "Micro E-mini S&P 500", "exchange": "CME", "multiplier": 5, "quarterly": True},
            "MNQ": {"name": "Micro E-mini Nasdaq-100", "exchange": "CME", "multiplier": 2, "quarterly": True},
            "MGC": {"name": "Micro Gold", "exchange": "COMEX", "multiplier": 10, "quarterly": False},
            "MCL": {"name": "Micro WTI Crude Oil", "exchange": "NYMEX", "multiplier": 100, "quarterly": False},
        }
        sym = root_symbol.upper()
        meta = specs.get(sym, specs["MES"])
        dt = now_utc or datetime.now(timezone.utc)
        if meta["quarterly"]:
            q_months = [3, 6, 9, 12]
            m = next((qm for qm in q_months if qm > dt.month or (qm == dt.month and dt.day < 12)), None)
            year = dt.year if m is not None else dt.year + 1
            month = m if m is not None else 3
        else:
            month = (dt.month % 12) + 1
            year = dt.year + (1 if month == 1 else 0)
        contract_ym = f"{year}{month:02d}"
        return {
            "symbol": sym,
            "description": meta["name"],
            "exchange": meta["exchange"],
            "contract_month": contract_ym,
            "point_multiplier_usd": meta["multiplier"],
            "pdt_exempt": True,
            "session": "23h_5d_Globex",
        }

    def fetch_flex_statement(self, token: str | None = None, query_id: str | None = None) -> dict[str, Any]:
        """Consulta el IBKR Flex Web Service oficial por HTTPS (funciona 24/7 con TWS cerrado)."""
        import xml.etree.ElementTree as ET
        import requests

        tok = (token or getattr(self.cfg, "ibkr_flex_token", "")).strip()
        qid = (query_id or getattr(self.cfg, "ibkr_flex_query_id", "")).strip()
        if not tok or not qid:
            return {
                "ok": False,
                "configured": False,
                "reason": "Configure IBKR_FLEX_TOKEN e IBKR_FLEX_QUERY_ID en .env para auditoría contable sin TWS.",
            }
        base = "https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService"
        try:
            r1 = requests.get(f"{base}/SendRequest", params={"t": tok, "q": qid, "v": "3"}, timeout=8.0)
            r1.raise_for_status()
            root1 = ET.fromstring(r1.text)
            status = (root1.findtext("Status") or "").strip()
            ref_code = (root1.findtext("ReferenceCode") or "").strip()
            if status != "Success" or not ref_code:
                return {"ok": False, "configured": True, "reason": root1.findtext("ErrorMessage") or "flex_send_failed"}

            time.sleep(1.0)
            r2 = requests.get(f"{base}/GetStatement", params={"t": tok, "q": ref_code, "v": "3"}, timeout=10.0)
            r2.raise_for_status()
            root2 = ET.fromstring(r2.text)
            eq_node = root2.find(".//EquitySummaryByReportDateInBase")
            nav = float(eq_node.attrib.get("total", "0")) if eq_node is not None else 0.0
            cash = float(eq_node.attrib.get("cash", "0")) if eq_node is not None else 0.0
            return {
                "ok": True,
                "configured": True,
                "reference_code": ref_code,
                "net_liquidation_usd": round(nav, 2),
                "cash_usd": round(cash, 2),
            }
        except Exception as exc:
            return {"ok": False, "configured": True, "reason": str(exc)}

