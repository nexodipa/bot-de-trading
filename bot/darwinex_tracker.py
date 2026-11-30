"""Auditor de Escalado de Capital Externo: Darwinex / Darwinex Zero y Binance Lead Trader (Proyecto Fehu ᚠ).

Evalúa de manera honesta y matemática qué tan cerca está la curva de retornos del bot
de calificar para asignación de capital institucional de terceros sin custodia:
1. Darwinex / Darwinex Zero (Conectado a IBKR):
   - Calcula el VaR mensual estimado al 95% y el multiplicador de normalización de riesgo
     (Darwinex ajusta todo DARWIN a un VaR mensual objetivo del 6.50%).
   - Verifica criterios de Experiencia (operaciones cerradas), Drawdown y Consistencia.
2. Binance Spot Copy Trading (Modo Lead Trader):
   - Verifica saldo mínimo requerido ($500 USDT), Drawdown (< 15%), Profit Factor (> 1.20)
     y proyecta ingresos por Profit Sharing (10%-15%) sobre capital copiado.
"""

from __future__ import annotations

import math
import os
import sqlite3
from typing import Any

from bot.config import BotConfig
from bot.performance import compute_performance, load_closed_trades
from bot.shadow_tracker import ShadowTracker


class CapitalScalingAuditor:
    TARGET_DARWIN_MONTHLY_VAR_PCT = 6.50

    def __init__(self, cfg: BotConfig) -> None:
        self.cfg = cfg

    def _collect_returns_pct(self) -> tuple[list[float], str]:
        live_trades = load_closed_trades(self.cfg.event_db_path)
        rets: list[float] = []
        if live_trades:
            for t in live_trades:
                try:
                    entry_v = float(t.get("entry_price", 0.0) or 0.0) * float(t.get("qty", 0.0) or 0.0)
                    pnl = float(t.get("pnl", 0.0) or 0.0)
                    if entry_v > 0:
                        rets.append((pnl / entry_v) * 100.0)
                except (TypeError, ValueError):
                    pass
            if rets:
                return rets, "live_closed_trades"

        if os.path.exists(self.cfg.event_db_path):
            try:
                conn = sqlite3.connect(self.cfg.event_db_path, timeout=5.0)
                try:
                    cur = conn.cursor()
                    cur.execute(
                        "SELECT net_pnl_pct FROM shadow_trades WHERE status != 'OPEN' AND net_pnl_pct IS NOT NULL ORDER BY id ASC"
                    )
                    sh_rets = [float(r[0]) for r in cur.fetchall() if r[0] is not None]
                    if sh_rets:
                        return sh_rets, "shadow_tracker_verified"
                finally:
                    conn.close()
            except Exception:
                pass
        return [], "warming_up"

    def evaluate_readiness(self, current_equity_usd: float = 0.0) -> dict[str, Any]:
        returns_pct, source = self._collect_returns_pct()
        n_trades = len(returns_pct)

        if n_trades >= 5:
            mean_r = sum(returns_pct) / n_trades
            variance = sum((r - mean_r) ** 2 for r in returns_pct) / max(n_trades - 1, 1)
            std_trade_pct = math.sqrt(variance)
            # Asumiendo ~20 operaciones/mes para proyectar VaR mensual al 95% (1.645 sigma)
            monthly_sigma = std_trade_pct * math.sqrt(min(max(n_trades, 12), 25))
            est_monthly_var_95 = round(max(1.2, 1.645 * monthly_sigma), 2)
        else:
            std_trade_pct = 0.0
            est_monthly_var_95 = 3.25  # Referencia base conservadora (1% riesgo por trade)

        var_multiplier = round(self.TARGET_DARWIN_MONTHLY_VAR_PCT / max(est_monthly_var_95, 0.5), 2)

        # Max Drawdown compuesto sobre la serie disponible
        peak = 100.0
        eq = 100.0
        max_dd_pct = 0.0
        gross_win = 0.0
        gross_loss = 0.0
        for r in returns_pct:
            eq *= 1.0 + (r / 100.0)
            peak = max(peak, eq)
            dd = ((peak - eq) / peak) * 100.0
            max_dd_pct = max(max_dd_pct, dd)
            if r > 0:
                gross_win += r
            elif r < 0:
                gross_loss += abs(r)

        pf = round(gross_win / gross_loss, 2) if gross_loss > 0 else (2.0 if gross_win > 0 else 0.0)
        experience_pct = round(min(100.0, (n_trades / 30.0) * 100.0), 1)

        darwinex_ready = n_trades >= 30 and max_dd_pct <= 10.0 and pf >= 1.15
        copy_trading_equity_gap = round(max(0.0, 500.0 - current_equity_usd), 2)
        binance_lead_ready = current_equity_usd >= 500.0 and n_trades >= 20 and max_dd_pct <= 15.0 and pf >= 1.20

        # Proyección conservadora: 2.5% retorno neto mensual con 12% Profit Sharing
        monthly_alpha_assumed = 0.025
        profit_share_rate = 0.12
        projections = [
            {
                "tier": "DarwinIA / Semilla Inicial ($25,000 EUR/USD)",
                "aum_usd": 25000,
                "est_monthly_fee_usd": round(25000 * monthly_alpha_assumed * 0.15, 2),
            },
            {
                "tier": "Binance Spot Copy ($10,000 AUM copiadores)",
                "aum_usd": 10000,
                "est_monthly_fee_usd": round(10000 * monthly_alpha_assumed * profit_share_rate, 2),
            },
            {
                "tier": "Escala Institucional ($100,000 AUM combinado)",
                "aum_usd": 100000,
                "est_monthly_fee_usd": round(100000 * monthly_alpha_assumed * 0.15, 2),
            },
        ]

        return {
            "data_source": source,
            "sample_trades": n_trades,
            "max_drawdown_pct": round(max_dd_pct, 2),
            "profit_factor": pf,
            "darwinex": {
                "ready": darwinex_ready,
                "experience_progress_pct": experience_pct,
                "est_monthly_var_95_pct": est_monthly_var_95,
                "target_darwin_var_pct": self.TARGET_DARWIN_MONTHLY_VAR_PCT,
                "darwin_risk_normalization_mult": var_multiplier,
                "performance_fee_pct": 15.0,
                "next_milestone": (
                    "Listo para vincular cuenta IBKR a Darwinex"
                    if darwinex_ready
                    else f"Acumular {max(0, 30 - n_trades)} cierres auditados adicionales manteniendo DD < 10%"
                ),
            },
            "binance_lead_trader": {
                "ready": binance_lead_ready,
                "min_equity_required_usd": 500.0,
                "current_equity_usd": round(current_equity_usd, 2),
                "equity_gap_usd": copy_trading_equity_gap,
                "profit_sharing_pct": "10% - 30%",
                "next_milestone": (
                    "Elegible para postular como Spot Lead Trader"
                    if binance_lead_ready
                    else f"Completar capital objetivo ($500 USD, faltan ${copy_trading_equity_gap:.2f}) y >= 20 trades"
                ),
            },
            "fee_revenue_projections": projections,
        }
