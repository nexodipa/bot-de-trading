"""Motor de Rendimiento Delta-Neutral, Dual Investment y Ruteo Zero-Fee en Binance (Proyecto Fehu ᚠ).

Incluye tres artefactos cuantitativos para Binance más allá de Spot direccional:
1. CashAndCarryEngine (Arbitraje de Tasa de Fondeo Spot + Perpetuo USDⓈ-M 1x):
   - Calcula APY neto descontando fricción real de ida y vuelta (Spot + Perp) y días de break-even.
   - Gestiona posiciones simuladas/auditadas en SQLite o ejecución real atómica de 2 patas
     (con rollback inmediato de la pata Spot si la cobertura en Perpetuos falla).
2. StablecoinZeroFeeRouter (USDT / USDC / FDUSD):
   - Evalúa desvíos de paridad (peg arbitrage) y compara el costo efectivo total
     (spread + comisión maker) de operar contra USDT vs pares promocionales 0% Maker (USDC/FDUSD).
3. DualInvestmentScanner (BUY-LOW PUTs & SELL-HIGH CALLs):
   - Lista las mejores oportunidades vigentes en `/sapi/v1/dci/product/list` para remunerar
     órdenes límite de entrada o toma de ganancias.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any

import requests

from bot.config import BotConfig
from bot.institutional_oracles import MultiVenueFundingOracle

log = logging.getLogger("binance_alpha")


def _f(val: Any, default: float = 0.0) -> float:
    try:
        if val is None:
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


class CashAndCarryEngine:
    """Escáner y gestor Delta-Neutral (Largo Spot + Corto Perpetuo 1x sin apalancamiento neto)."""

    # Fricción realista ida y vuelta (Spot Maker con BNB 0.075% + Perp Maker 0.02% = 0.095% x 2 = 0.19%)
    ROUND_TRIP_FEE_PCT = 0.19

    def __init__(self, cfg: BotConfig) -> None:
        self.cfg = cfg
        self._ensure_table()

    def _ensure_table(self) -> None:
        if not self.cfg.event_db_path:
            return
        try:
            conn = sqlite3.connect(self.cfg.event_db_path, timeout=5.0)
            try:
                with conn:
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS cash_carry_positions (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            symbol TEXT NOT NULL,
                            mode TEXT NOT NULL,
                            notional_usdt REAL NOT NULL,
                            spot_entry REAL NOT NULL,
                            perp_entry REAL NOT NULL,
                            entry_apy_pct REAL NOT NULL,
                            opened_ts TEXT NOT NULL,
                            status TEXT NOT NULL DEFAULT 'OPEN'
                        )
                        """
                    )
            finally:
                conn.close()
        except Exception as exc:
            log.debug("No se pudo inicializar tabla cash_carry_positions: %s", exc)

    def scan_opportunities(self, symbols: list[str] | None = None) -> list[dict[str, Any]]:
        rows = MultiVenueFundingOracle.fetch_binance_funding(symbols or self.cfg.symbols_to_trade)
        opportunities: list[dict[str, Any]] = []
        min_apy = float(getattr(self.cfg, "cash_and_carry_min_apy_pct", 12.0))

        for r in rows:
            gross_apy = _f(r.get("annualized_apy_pct"))
            daily_yield_pct = gross_apy / 365.0
            breakeven_days = (
                round(self.ROUND_TRIP_FEE_PCT / daily_yield_pct, 1)
                if daily_yield_pct > 0.005
                else None
            )
            # Capital se divide 50% en Spot y 50% margen colateral 1x en USD-M -> rendimiento sobre capital total = gross_apy / 2
            effective_capital_apy = round(gross_apy * 0.50, 2)
            net_30d_pct = round((daily_yield_pct * 30.0 * 0.50) - (self.ROUND_TRIP_FEE_PCT * 0.50), 2)
            actionable = gross_apy >= min_apy and (breakeven_days is not None and breakeven_days <= 12.0)

            opportunities.append(
                {
                    "symbol": r["symbol"],
                    "mark_price": r["mark_price"],
                    "index_price": r["index_price"],
                    "basis_pct": r["basis_pct"],
                    "funding_8h_pct": r["funding_8h_pct"],
                    "perp_gross_apy_pct": gross_apy,
                    "effective_1x_capital_apy_pct": effective_capital_apy,
                    "est_net_30d_return_pct": net_30d_pct,
                    "breakeven_days": breakeven_days,
                    "actionable": actionable,
                }
            )
        opportunities.sort(key=lambda x: x["perp_gross_apy_pct"], reverse=True)
        return opportunities

    def list_positions(self) -> list[dict[str, Any]]:
        if not os.path.exists(self.cfg.event_db_path):
            return []
        try:
            conn = sqlite3.connect(self.cfg.event_db_path, timeout=5.0)
            try:
                cur = conn.cursor()
                cur.execute(
                    "SELECT id, symbol, mode, notional_usdt, spot_entry, perp_entry, entry_apy_pct, opened_ts, status "
                    "FROM cash_carry_positions ORDER BY id DESC LIMIT 10"
                )
                return [
                    {
                        "id": row[0],
                        "symbol": row[1],
                        "mode": row[2],
                        "notional_usdt": row[3],
                        "spot_entry": row[4],
                        "perp_entry": row[5],
                        "entry_apy_pct": row[6],
                        "opened_ts": row[7],
                        "status": row[8],
                    }
                    for row in cur.fetchall()
                ]
            finally:
                conn.close()
        except Exception:
            return []

    def open_delta_neutral(
        self,
        symbol: str,
        total_capital_usdt: float = 50.0,
        dry_run: bool | None = None,
        exec_client: Any | None = None,
    ) -> dict[str, Any]:
        """Abre cobertura Delta-Neutral (50% Spot BUY + 50% Perp 1x SHORT).

        Por seguridad institucional, usa `dry_run=True` salvo autorización explícita,
        y aplica rollback de Spot si falla el envío de la pata corta en Futuros.
        """
        is_dry = self.cfg.cash_and_carry_dry_run if dry_run is None else bool(dry_run)
        sym = symbol.upper()
        opps = self.scan_opportunities([sym])
        if not opps:
            return {"ok": False, "reason": f"funding_unavailable_for_{sym}"}

        top = opps[0]
        leg_usdt = round(max(total_capital_usdt, 20.0) * 0.50, 2)
        spot_px = _f(top["index_price"]) or _f(top["mark_price"])
        perp_px = _f(top["mark_price"])
        apy = _f(top["perp_gross_apy_pct"])

        mode = "DRY_RUN_PAPER" if is_dry else "LIVE_HEDGED"
        if not is_dry:
            if not self.cfg.allow_real_trading or self.cfg.use_testnet:
                return {"ok": False, "reason": "real_trading_disabled_in_config"}
            if exec_client is None:
                from bot.binance_client import BinanceExecutionClient
                exec_client = BinanceExecutionClient(self.cfg)
            raw_client = exec_client.client
            spot_qty = 0.0
            try:
                spot_order = raw_client.create_order(
                    symbol=sym,
                    side="BUY",
                    type="MARKET",
                    quoteOrderQty=f"{leg_usdt:.2f}",
                )
                spot_qty = _f(spot_order.get("executedQty"))
                if spot_qty <= 0:
                    return {"ok": False, "reason": "spot_leg_zero_fill"}

                raw_client.futures_change_leverage(symbol=sym, leverage=1)
                raw_client.futures_create_order(
                    symbol=sym,
                    side="SELL",
                    type="MARKET",
                    quantity=spot_qty,
                )
            except Exception as exc:
                # Rollback atómico: nunca dejar pata Spot expuesta sin su cobertura corta
                if spot_qty > 0:
                    try:
                        raw_client.create_order(
                            symbol=sym,
                            side="SELL",
                            type="MARKET",
                            quantity=spot_qty,
                        )
                    except Exception as rb_exc:
                        log.error("CRÍTICO: fallo rollback Cash-and-Carry en %s: %s", sym, rb_exc)
                return {"ok": False, "reason": f"perp_leg_failed_rolled_back:{exc}"}

        now_iso = datetime.now(timezone.utc).isoformat()
        conn = sqlite3.connect(self.cfg.event_db_path, timeout=5.0)
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO cash_carry_positions
                    (symbol, mode, notional_usdt, spot_entry, perp_entry, entry_apy_pct, opened_ts, status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'OPEN')
                    """,
                    (sym, mode, leg_usdt * 2.0, spot_px, perp_px, apy, now_iso),
                )
        finally:
            conn.close()

        return {
            "ok": True,
            "symbol": sym,
            "mode": mode,
            "total_capital_usdt": round(leg_usdt * 2.0, 2),
            "spot_entry": spot_px,
            "perp_entry": perp_px,
            "perp_gross_apy_pct": apy,
            "effective_capital_apy_pct": top["effective_1x_capital_apy_pct"],
            "breakeven_days": top["breakeven_days"],
        }


class StablecoinZeroFeeRouter:
    """Ruteador inteligente 0% Maker Fee (USDC/FDUSD) y monitor de arbitraje de paridad."""

    BOOK_TICKER_URL = "https://api.binance.com/api/v3/ticker/bookTicker"

    @classmethod
    def analyze_stablecoin_rails(cls, base_asset: str = "BTC", timeout: float = 4.0) -> dict[str, Any]:
        base = base_asset.upper().replace("USDT", "")
        pairs = ["USDCUSDT", "FDUSDUSDT", f"{base}USDT", f"{base}USDC", f"{base}FDUSD"]
        try:
            resp = requests.get(
                cls.BOOK_TICKER_URL,
                params={"symbols": json.dumps(pairs, separators=(",", ":"))},
                timeout=timeout,
            )
            resp.raise_for_status()
            books = {str(r.get("symbol")): r for r in resp.json() if isinstance(r, dict)}
        except Exception as exc:
            log.debug("No se pudo consultar bookTicker stablecoins: %s", exc)
            return {"ok": False, "reason": str(exc), "pegs": [], "best_execution_pair": f"{base}USDT"}

        pegs: list[dict[str, Any]] = []
        depegged_quotes: set[str] = set()
        for stable_sym in ("USDCUSDT", "FDUSDUSDT"):
            b = books.get(stable_sym)
            if not b:
                continue
            bid = _f(b.get("bidPrice"))
            ask = _f(b.get("askPrice"))
            mid = (bid + ask) / 2.0 if (bid > 0 and ask > 0) else 0.0
            depeg_bps = round((mid - 1.0) * 10000.0, 2) if mid > 0 else 0.0
            arb_signal = "PARITY_NORMAL"
            if abs(depeg_bps) >= 35.0:
                arb_signal = "DEPEG_CAUTION"
                depegged_quotes.add(stable_sym.replace("USDT", ""))
            elif mid > 0 and ask <= 0.9986:
                arb_signal = "BUY_DISCOUNT_PEG"
            elif bid >= 1.0014:
                arb_signal = "SELL_PREMIUM_PEG"
            pegs.append(
                {
                    "pair": stable_sym,
                    "bid": round(bid, 5),
                    "ask": round(ask, 5),
                    "deviation_bps": depeg_bps,
                    "signal": arb_signal,
                }
            )

        # Comparación de costo efectivo Maker (Spread/2 + Maker Fee en bps)
        # USDT Maker con BNB = 7.5 bps; USDC / FDUSD promocional Maker = 0.0 bps
        fee_schedule_bps = {f"{base}USDT": 7.5, f"{base}USDC": 0.0, f"{base}FDUSD": 0.0}
        route_scores: list[dict[str, Any]] = []
        for cand, maker_bps in fee_schedule_bps.items():
            quote_ccy = cand.replace(base, "")
            if quote_ccy in depegged_quotes:
                continue
            b = books.get(cand)
            if not b:
                continue
            bid = _f(b.get("bidPrice"))
            ask = _f(b.get("askPrice"))
            if bid <= 0 or ask <= 0:
                continue
            spread_bps = ((ask - bid) / bid) * 10000.0
            all_in_bps = round((spread_bps * 0.5) + maker_bps, 2)
            route_scores.append(
                {
                    "symbol": cand,
                    "spread_bps": round(spread_bps, 2),
                    "maker_fee_bps": maker_bps,
                    "effective_cost_bps": all_in_bps,
                }
            )
        route_scores.sort(key=lambda r: r["effective_cost_bps"])
        best_pair = route_scores[0]["symbol"] if route_scores else f"{base}USDT"
        savings_bps = 0.0
        usdt_ref = next((r["effective_cost_bps"] for r in route_scores if r["symbol"] == f"{base}USDT"), None)
        if usdt_ref is not None and route_scores:
            savings_bps = round(max(0.0, usdt_ref - route_scores[0]["effective_cost_bps"]), 2)

        return {
            "ok": True,
            "base_asset": base,
            "best_execution_pair": best_pair,
            "estimated_savings_bps": savings_bps,
            "routes": route_scores,
            "pegs": pegs,
        }


class DualInvestmentScanner:
    """Escáner no intrusivo de productos Dual Investment PUT (Buy-Low) y CALL (Sell-High)."""

    @staticmethod
    def scan_best_dual_yields(cfg: BotConfig, client: Any | None = None) -> list[dict[str, Any]]:
        if client is None:
            if not cfg.binance_api_key or cfg.use_testnet:
                return []
            try:
                from bot.binance_client import BinanceExecutionClient
                client = BinanceExecutionClient(cfg).client
            except Exception:
                return []

        results: list[dict[str, Any]] = []
        for asset in cfg.earn_dual_assets_list[:3]:
            for opt_type, invest_coin, label in (
                ("PUT", "USDT", "BUY_LOW"),
                ("CALL", asset, "SELL_HIGH"),
            ):
                try:
                    res = client._request_margin_api(
                        "get",
                        "dci/product/list",
                        signed=True,
                        data={
                            "optionType": opt_type,
                            "exercisedCoin": asset if opt_type == "PUT" else "USDT",
                            "investCoin": invest_coin,
                            "pageSize": 30,
                        },
                    )
                    items = res.get("list", []) if isinstance(res, dict) else []
                    valid = [
                        p
                        for p in items
                        if p.get("canPurchase") and 1 <= int(_f(p.get("duration"), 99)) <= cfg.earn_dual_max_duration_days
                    ]
                    if valid:
                        top = max(valid, key=lambda p: _f(p.get("apr")))
                        results.append(
                            {
                                "asset": asset,
                                "strategy": label,
                                "strike_price": _f(top.get("strikePrice")),
                                "duration_days": int(_f(top.get("duration"))),
                                "apr_pct": round(_f(top.get("apr")) * 100.0, 2),
                                "min_amount": _f(top.get("minAmount")),
                                "invest_coin": invest_coin,
                            }
                        )
                except Exception as exc:
                    log.debug("Dual scan (%s/%s) no disponible: %s", asset, label, exc)
        results.sort(key=lambda r: r["apr_pct"], reverse=True)
        return results
