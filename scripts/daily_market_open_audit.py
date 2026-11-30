from __future__ import annotations

import argparse
import html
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
from bot.telemetry import TelegramNotifier
from bot.yfinance_engine import YFinanceDataEngine


def run_daily_audit(send_telegram: bool = False) -> int:
    cfg = BotConfig.from_env()
    now_utc = datetime.now(timezone.utc)
    cutoff_24h = (now_utc - timedelta(hours=24)).isoformat()

    print(f"=== AUDITORIA DIARIA FEHU | {now_utc.strftime('%Y-%m-%d %H:%M:%S')} UTC ===")

    err_count = 0
    cb_state = "NORMAL"
    st = {"open_count": 0, "closed_count": 0, "win_rate_pct": None, "profit_factor": None, "avg_net_pnl_pct": 0.0}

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
            err_count = len(errs)
            print(f"\n[2] ERRORES EN ULTIMAS 24H ({err_count}):")
            for eid, ets, emode, esym, eev, epay in errs:
                print(f"  ! ID={eid} {ets} [{emode}/{esym}] {eev}: {str(epay)[:160]}")

            cur.execute("SELECT key, value_json FROM bot_state WHERE key IN ('admin:trading_paused', 'circuit_breaker:global', 'binance_square:rate_limit')")
            print("\n[3] ESTADO DE CERROJOS Y GOBIERNO:")
            for k, v in cur.fetchall():
                print(f"  - {k}: {v[:180]}")
                if k == "circuit_breaker:global":
                    try:
                        cb_state = str(json.loads(v).get("status", "NORMAL"))
                    except Exception:
                        pass
        finally:
            conn.close()

        st = ShadowTracker(db_path).get_summary()
        print("\n[4] SHADOW TRACKER (EXPECTATIVA EN VIVO):")
        print(f"  {json.dumps(st, ensure_ascii=False)}")

    # 2. Mercado Cripto Spot (Binance)
    print("\n[5] MERCADO CRIPTO SPOT (BINANCE - 4h):")
    b_data = BinanceDataClient(cfg)
    crypto_bullish: list[str] = []
    btc_line = "n/d"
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
            if sym == "BTCUSDT":
                btc_line = f"${price:,.2f} ({reg.name}, RSI {rsi14:.1f})"
            if reg.name == "bullish_trend":
                crypto_bullish.append(f"{sym} (${price:,.2f}, RSI {rsi14:.1f})")
        except Exception as exc:
            print(f"  ! {sym}: Error consultando klines: {exc}")

    # 3. Mercado Acciones / ETFs EE. UU. (yfinance / IBKR)
    print("\n[6] BOLSA EE. UU. / ETFs (YFINANCE / IBKR - 1h):")
    yf_eng = YFinanceDataEngine()
    eq_bullish: list[str] = []
    spy_line = "n/d"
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
            if ticker == "SPY":
                spy_line = f"${price_eq:,.2f} ({reg_eq.name}, RSI {rsi_eq:.1f})"
            if reg_eq.name == "bullish_trend":
                eq_bullish.append(f"{ticker} (${price_eq:,.2f}, RSI {rsi_eq:.1f})")
        except Exception as exc:
            print(f"  ! {ticker}: Aviso consulta bursatil: {exc}")

    # 4. Oráculos Institucionales (Deribit DVOL/Skew + Funding + Macro VIX)
    oracle_line = "n/d"
    carry_line = "n/d"
    try:
        from bot.institutional_oracles import InstitutionalOracleHub
        snap = InstitutionalOracleHub().snapshot(cfg.symbols_to_trade)
        dvol_v = ((snap.get("deribit") or {}).get("btc_dvol") or {}).get("dvol", 0.0)
        skew_s = ((snap.get("deribit") or {}).get("btc_skew") or {}).get("stance", "n/d")
        vix_v = (snap.get("macro") or {}).get("vix", 0.0)
        oracle_line = f"DVOL {dvol_v} | Skew {skew_s} | VIX {vix_v}"
        f_rows = (snap.get("funding") or {}).get("binance_usdm") or []
        if f_rows:
            top_f = f_rows[0]
            carry_line = f"{top_f['symbol']} ({top_f['annualized_apy_pct']}% APY bruto)"
        print(f"\n[6b] ORACULOS INSTITUCIONALES: {oracle_line} | Top Carry: {carry_line}")
    except Exception as orc_err:
        print(f"\n[6b] Aviso oraculos: {orc_err}")

    if send_telegram and cfg.telegram_enabled:
        c_bull = ", ".join(crypto_bullish) if crypto_bullish else "Ninguno (mercado defensivo)"
        e_bull = ", ".join(eq_bullish) if eq_bullish else "Ninguno (mercado defensivo)"
        wr_txt = f"{st['win_rate_pct']:.1f}%" if st["win_rate_pct"] is not None else "n/d"
        msg = (
            "🔔 <b>APERTURA WALL STREET &amp; AUDITORÍA DIARIA — FEHU (ᚠ)</b>\n"
            f"📅 <i>{now_utc.strftime('%d/%m/%Y %H:%M')} UTC</i>\n\n"
            "🛡️ <b>SALUD DEL SISTEMA (24H)</b>\n"
            f"• <b>Errores registrados:</b> <code>{err_count}</code>\n"
            f"• <b>Cerrojo Global:</b> <code>{html.escape(cb_state)}</code>\n"
            f"• <b>Shadow Tracker:</b> <code>{st['open_count']}</code> abiertas | <code>{st['closed_count']}</code> cerradas (WR: <code>{wr_txt}</code>)\n\n"
            "📈 <b>LECTURA MULTIMERCADO &amp; ORÁCULOS</b>\n"
            f"• <b>Bitcoin (BTCUSDT):</b> <code>{html.escape(btc_line)}</code>\n"
            f"• <b>S&amp;P 500 (SPY):</b> <code>{html.escape(spy_line)}</code>\n"
            f"• <b>Oráculos Derivados/Macro:</b> <code>{html.escape(oracle_line)}</code>\n"
            f"• <b>Mejor Cash-and-Carry 1x:</b> <code>{html.escape(carry_line)}</code>\n"
            f"• <b>Cripto en Tendencia Alcista:</b> {html.escape(c_bull)}\n"
            f"• <b>Acciones en Tendencia Alcista:</b> {html.escape(e_bull)}"
        )
        TelegramNotifier(cfg).send(msg, category="tearsheet")
        print("\n[7] Resumen de apertura enviado a Telegram privado.")

    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--send-telegram", action="store_true")
    args = parser.parse_args()
    raise SystemExit(run_daily_audit(send_telegram=args.send_telegram))
