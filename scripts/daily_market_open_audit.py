from __future__ import annotations

import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bot.binance_client import BinanceDataClient
from bot.config import BotConfig
from bot.indicators import atr, rsi
from bot.regime import classify_market
from bot.shadow_tracker import ShadowTracker
from bot.yfinance_engine import YFinanceDataEngine


def run_daily_audit() -> int:
    cfg = BotConfig.from_env()
    now_utc = datetime.now(timezone.utc)
    cutoff_24h = (now_utc - timedelta(hours=24)).isoformat()

    print(f"=== AUDITORIA DIARIA FEHU | {now_utc.strftime('%Y-%m-%d %H:%M:%S')} UTC ===")

    # 1. Telemetría SQLite 24h y estado de cerrojos
    db_path = str(ROOT / cfg.event_db_path)
    if os.path.exists(db_path):
        conn = sqlite3.connect(db_path, timeout=5.0)
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT mode, event, COUNT(*), MAX(ts)
                FROM events
                WHERE ts >= ?
                GROUP BY mode, event
                ORDER BY COUNT(*) DESC
                """,
                (cutoff_24h,),
            )
            print("\n[1] EVENTOS ULTIMAS 24H:")
            rows = cur.fetchall()
            if not rows:
                print("  (Sin eventos registrados en las ultimas 24h)")
            for mode, ev, cnt, last_ts in rows:
                print(f"  - {mode} | {ev}: {cnt} (ultimo: {last_ts})")

            cur.execute(
                """
                SELECT id, ts, mode, symbol, event, payload_json
                FROM events
                WHERE ts >= ? AND (event LIKE '%error%' OR event LIKE '%fail%')
                ORDER BY id DESC LIMIT 10
                """,
                (cutoff_24h,),
            )
            errs = cur.fetchall()
            print(f"\n[2] ERRORES EN ULTIMAS 24H ({len(errs)}):")
            for eid, ets, emode, esym, eev, epay in errs:
                print(f"  ! ID={eid} {ets} [{emode}/{esym}] {eev}: {str(epay)[:160]}")

            cur.execute("SELECT key, value_json FROM bot_state WHERE key IN ('admin:trading_paused', 'circuit_breaker:global', 'binance_square:rate_limit')")
            print("\n[3] ESTADO DE CERROJOS Y GOBIERNO:")
            for k, v in cur.fetchall():
                print(f"  - {k}: {v[:180]}")
        finally:
            conn.close()

        st = ShadowTracker(db_path).get_summary()
        print("\n[4] SHADOW TRACKER (EXPECTATIVA EN VIVO):")
        print(f"  {json.dumps(st, ensure_ascii=False)}")

    # 2. Mercado Cripto Spot (Binance)
    print("\n[5] MERCADO CRIPTO SPOT (BINANCE - 4h):")
    b_data = BinanceDataClient(cfg)
    for sym in cfg.symbols_to_trade:
        try:
            df = b_data.get_klines(sym, "4h", 220)
            closed = df.iloc[:-1].copy()
            price = float(closed["close"].iloc[-1])
            rsi14 = float(rsi(closed["close"].astype(float), 14).iloc[-1])
            atr14 = float(atr(closed["high"].astype(float), closed["low"].astype(float), closed["close"].astype(float), 14).iloc[-1])
            atr_pct = (atr14 / price) * 100.0 if price > 0 else 0.0
            reg = classify_market(closed, cfg)
            print(f"  - {sym:<9} Precio=${price:>10,.4f} | Regimen={reg.name:<14} | RSI14={rsi14:>5.1f} | ATR%={atr_pct:>4.2f}%")
        except Exception as exc:
            print(f"  ! {sym}: Error consultando klines: {exc}")

    # 3. Mercado Acciones / ETFs EE. UU. (yfinance / IBKR)
    print("\n[6] BOLSA EE. UU. / ETFs (YFINANCE / IBKR - 1h):")
    yf_eng = YFinanceDataEngine()
    for ticker in cfg.ibkr_symbols_list:
        try:
            df_eq = yf_eng.get_klines(ticker, interval="1h", limit=120)
            if df_eq is None or len(df_eq) < 30:
                px = yf_eng.get_last_price(ticker)
                print(f"  - {ticker:<6} Precio=${px:>8.2f} | Historial corto")
                continue
            price_eq = float(df_eq["close"].iloc[-1])
            rsi_eq = float(rsi(df_eq["close"].astype(float), 14).iloc[-1])
            reg_eq = classify_market(df_eq, cfg)
            print(f"  - {ticker:<6} Precio=${price_eq:>8.2f} | Regimen={reg_eq.name:<14} | RSI14={rsi_eq:>5.1f}")
        except Exception as exc:
            print(f"  ! {ticker}: Aviso consulta bursatil: {exc}")

    return 0


if __name__ == "__main__":
    raise SystemExit(run_daily_audit())
