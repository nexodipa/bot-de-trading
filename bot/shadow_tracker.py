from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone
from typing import Any


class ShadowTracker:
    """Rastreador en tiempo real de expectativa matemática (Shadow Paper Trading).

    Registra señales reales con spread y comisiones efectivas del libro en una tabla dedicada
    (`shadow_trades`), incluso cuando la cuenta real no entra por falta de saldo o tope de correlación.
    """

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._init_table()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path, timeout=5.0)

    def _init_table(self) -> None:
        if not self.db_path:
            return
        try:
            conn = self._connect()
            try:
                with conn:
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS shadow_trades (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            symbol TEXT NOT NULL,
                            strategy_mode TEXT NOT NULL,
                            entry_ts TEXT NOT NULL,
                            entry_price REAL NOT NULL,
                            stop_price REAL NOT NULL,
                            take_price REAL NOT NULL,
                            fee_rate REAL NOT NULL,
                            status TEXT NOT NULL DEFAULT 'OPEN',
                            exit_ts TEXT,
                            exit_price REAL,
                            close_reason TEXT,
                            net_pnl_pct REAL,
                            note TEXT
                        )
                        """
                    )
            finally:
                conn.close()
        except Exception as exc:
            logging.debug("ShadowTracker init error: %s", exc)

    def record_signal(
        self,
        symbol: str,
        strategy_mode: str,
        entry_price: float,
        stop_price: float,
        take_price: float,
        fee_rate: float = 0.001,
        note: str = "",
        entry_ts: str | None = None,
    ) -> bool:
        if not self.db_path or entry_price <= 0 or stop_price <= 0 or take_price <= entry_price:
            return False
        sym = symbol.upper()
        ts = entry_ts or datetime.now(timezone.utc).isoformat()
        try:
            conn = self._connect()
            try:
                cur = conn.cursor()
                cur.execute(
                    "SELECT id FROM shadow_trades WHERE symbol = ? AND status = 'OPEN' LIMIT 1",
                    (sym,),
                )
                if cur.fetchone() is not None:
                    return False
                with conn:
                    conn.execute(
                        """
                        INSERT INTO shadow_trades
                        (symbol, strategy_mode, entry_ts, entry_price, stop_price, take_price, fee_rate, status, note)
                        VALUES (?, ?, ?, ?, ?, ?, ?, 'OPEN', ?)
                        """,
                        (sym, str(strategy_mode), ts, float(entry_price), float(stop_price), float(take_price), float(fee_rate), str(note)),
                    )
                return True
            finally:
                conn.close()
        except Exception as exc:
            logging.debug("ShadowTracker record_signal error: %s", exc)
            return False

    def update_open_trades(
        self,
        symbol: str,
        high: float,
        low: float,
        close: float,
        exit_ts: str | None = None,
    ) -> list[dict[str, Any]]:
        if not self.db_path:
            return []
        sym = symbol.upper()
        ts = exit_ts or datetime.now(timezone.utc).isoformat()
        closed_list: list[dict[str, Any]] = []
        try:
            conn = self._connect()
            try:
                cur = conn.cursor()
                cur.execute(
                    "SELECT id, entry_price, stop_price, take_price, fee_rate FROM shadow_trades WHERE symbol = ? AND status = 'OPEN'",
                    (sym,),
                )
                rows = cur.fetchall()
                for row_id, entry_px, stop_px, take_px, fee_r in rows:
                    exit_px = None
                    reason = None
                    # Criterio conservador: si la misma vela toca stop y take, priorizar stop_loss
                    if low <= stop_px:
                        exit_px = float(stop_px)
                        reason = "stop_loss"
                    elif high >= take_px:
                        exit_px = float(take_px)
                        reason = "take_profit"

                    if exit_px is not None and reason is not None:
                        gross_pct = ((exit_px - entry_px) / entry_px) * 100.0
                        net_pct = round(gross_pct - (float(fee_r) * 2.0 * 100.0), 4)
                        with conn:
                            conn.execute(
                                """
                                UPDATE shadow_trades
                                SET status = 'CLOSED', exit_ts = ?, exit_price = ?, close_reason = ?, net_pnl_pct = ?
                                WHERE id = ?
                                """,
                                (ts, exit_px, reason, net_pct, row_id),
                            )
                        closed_list.append({"id": row_id, "symbol": sym, "reason": reason, "net_pnl_pct": net_pct})
            finally:
                conn.close()
        except Exception as exc:
            logging.debug("ShadowTracker update_open_trades error: %s", exc)
        return closed_list

    def get_summary(self) -> dict[str, Any]:
        if not self.db_path:
            return {"open_count": 0, "closed_count": 0, "win_rate_pct": None, "profit_factor": None, "avg_net_pnl_pct": 0.0}
        try:
            conn = self._connect()
            try:
                cur = conn.cursor()
                cur.execute("SELECT COUNT(*) FROM shadow_trades WHERE status = 'OPEN'")
                open_cnt = int(cur.fetchone()[0])
                cur.execute("SELECT net_pnl_pct FROM shadow_trades WHERE status = 'CLOSED' AND net_pnl_pct IS NOT NULL")
                pnls = [float(r[0]) for r in cur.fetchall()]
                closed_cnt = len(pnls)
                if closed_cnt == 0:
                    return {"open_count": open_cnt, "closed_count": 0, "win_rate_pct": None, "profit_factor": None, "avg_net_pnl_pct": 0.0}
                wins = [p for p in pnls if p > 0]
                losses = [abs(p) for p in pnls if p <= 0]
                wr = round((len(wins) / closed_cnt) * 100.0, 2)
                pf = round(sum(wins) / sum(losses), 2) if sum(losses) > 0 else (99.0 if wins else 0.0)
                avg_pnl = round(sum(pnls) / closed_cnt, 4)
                return {
                    "open_count": open_cnt,
                    "closed_count": closed_cnt,
                    "win_rate_pct": wr,
                    "profit_factor": pf,
                    "avg_net_pnl_pct": avg_pnl,
                }
            finally:
                conn.close()
        except Exception:
            return {"open_count": 0, "closed_count": 0, "win_rate_pct": None, "profit_factor": None, "avg_net_pnl_pct": 0.0}
