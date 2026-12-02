from __future__ import annotations

import ipaddress
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bot.binance_client import BinanceDataClient, BinanceExecutionClient
from bot.binance_square import (
    BinanceSquareContentGenerator,
    BinanceSquarePublisher,
    enforce_square_community_compliance,
)
from bot.config import BotConfig
from bot.earn_manager import build_earn_manager
from bot.growth_traffic_engine import HighROIScreener, HuggingFaceSentimentEngine
from bot.indicators import atr, rsi
from bot.regime import classify_market
from bot.shadow_tracker import ShadowTracker
from bot.yfinance_engine import YFinanceDataEngine

_CACHE_LOCK = threading.Lock()
_OVERVIEW_BAL_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
_RADAR_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
_ALPHA_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}

FEHU_ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 192 192">
  <rect width="192" height="192" rx="38" fill="#0b0f17"/>
  <rect x="10" y="10" width="172" height="172" rx="30" fill="none" stroke="#1f2937" stroke-width="3"/>
  <path d="M74 148V44M74 68L124 38M74 102L118 76" stroke="#e5b84b" stroke-width="11" stroke-linecap="round" stroke-linejoin="round" fill="none"/>
  <circle cx="136" cy="136" r="10" fill="#10b981"/>
</svg>"""

FEHU_MANIFEST_JSON = json.dumps(
    {
        "name": "Proyecto Fehu (ᚠ) · Control Cuantitativo",
        "short_name": "Fehu Quant",
        "description": "Centro de Control Operativo Multi-Mercado — Binance Spot, Earn, Bolsa EE. UU. y Binance Square",
        "start_url": "/fehu",
        "scope": "/",
        "display": "standalone",
        "background_color": "#0b0f17",
        "theme_color": "#0b0f17",
        "icons": [
            {"src": "/fehu-icon.svg", "sizes": "192x192", "type": "image/svg+xml", "purpose": "any maskable"},
            {"src": "/fehu-icon.svg", "sizes": "512x512", "type": "image/svg+xml", "purpose": "any maskable"},
        ],
    },
    ensure_ascii=False,
    indent=2,
)

FEHU_SW_JS = """self.addEventListener('install', e => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', e => {
  if (e.request.method !== 'GET') return;
  e.respondWith(fetch(e.request).catch(() => caches.match(e.request)));
});
"""


def is_authorized_local_or_lan(client_ip: str) -> bool:
    if not client_ip:
        return False
    clean_ip = client_ip.split("%")[0].strip()
    if clean_ip in {"127.0.0.1", "::1", "localhost"}:
        return True
    try:
        addr = ipaddress.ip_address(clean_ip)
        return bool(addr.is_loopback or addr.is_private)
    except ValueError:
        return False


def _fetch_cached_balances(cfg: BotConfig) -> dict[str, Any]:
    now = time.time()
    with _CACHE_LOCK:
        if _OVERVIEW_BAL_CACHE["data"] is not None and (now - float(_OVERVIEW_BAL_CACHE["ts"])) < 20.0:
            return _OVERVIEW_BAL_CACHE["data"]

    balances: list[dict[str, Any]] = []
    earn_info: dict[str, Any] = {"usdt_flexible": 0.0, "apr_pct": 0.0, "write_enabled": True}
    total_usdt_est = 0.0

    try:
        exec_c = BinanceExecutionClient(cfg)
        raw_tickers = exec_c.client.get_all_tickers() or []
        px_map = {str(t.get("symbol")): float(t.get("price", 0.0) or 0.0) for t in raw_tickers if isinstance(t, dict) and t.get("symbol")}
        acct = exec_c.client.get_account() or {}

        for row in acct.get("balances", []):
            asset = str(row.get("asset") or "").upper()
            if not asset or asset.startswith("LD"):
                continue  # Omitir recibos espejo LD* de Simple Earn para no duplicar contabilidad
            free_v = float(row.get("free", 0.0) or 0.0)
            locked_v = float(row.get("locked", 0.0) or 0.0)
            total_v = free_v + locked_v
            if total_v <= 0 and asset not in {"USDT", "BNB"}:
                continue
            if asset in {"USDT", "USDC", "FDUSD"}:
                usd_val = total_v * (px_map.get(f"{asset}USDT", 1.0) if asset != "USDT" else 1.0)
            else:
                px = px_map.get(f"{asset}USDT", 0.0)
                usd_val = total_v * px
            total_usdt_est += usd_val
            if usd_val >= 0.01 or asset in {"USDT", "BNB"}:
                balances.append(
                    {
                        "asset": asset,
                        "free": round(free_v, 6),
                        "locked": round(locked_v, 6),
                        "usd_est": round(usd_val, 2),
                    }
                )
        balances.sort(key=lambda x: (x["asset"] != "USDT", -x["usd_est"]))

        em = build_earn_manager(cfg, exec_c.client)
        if em is not None:
            pos_list = em.flexible_positions()
            earn_total_usd = 0.0
            for p in pos_list:
                e_asset = str(p.get("asset") or "").upper()
                e_amt = float(p.get("totalAmount", 0.0) or 0.0)
                e_px = 1.0 if e_asset == "USDT" else px_map.get(f"{e_asset}USDT", 0.0)
                e_usd = e_amt * e_px
                earn_total_usd += e_usd
                if e_asset == "USDT":
                    base_apr = float(p.get("latestAnnualPercentageRate", 0.0) or 0.0) * 100.0
                    tier_map = p.get("tierAnnualPercentageRate") or {}
                    tier_bonus = max((float(v or 0.0) * 100.0 for v in tier_map.values()), default=0.0) if isinstance(tier_map, dict) else 0.0
                    earn_info["usdt_flexible"] = round(e_amt, 4)
                    earn_info["apr_pct"] = round(base_apr + tier_bonus, 2)
            earn_info["total_earn_usd"] = round(earn_total_usd, 2)
            total_usdt_est += earn_total_usd
    except Exception as exc:
        earn_info["error"] = str(exc)

    res = {
        "balances": balances,
        "total_usdt_est": round(total_usdt_est, 2),
        "earn": earn_info,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    with _CACHE_LOCK:
        _OVERVIEW_BAL_CACHE["ts"] = now
        _OVERVIEW_BAL_CACHE["data"] = res
    return res


def build_fehu_overview(cfg: BotConfig) -> dict[str, Any]:
    db_path = cfg.event_db_path
    admin_paused = False
    cb_state = {"status": "NORMAL", "paused": False, "drawdown": 0.0, "reason": "ok"}
    square_state = {"last_post_ts": 0.0, "hourly_count": 0, "restricted": False, "last_post_id": "", "last_link": ""}
    lease_alive = False
    recent_events: list[dict[str, Any]] = []

    if os.path.exists(db_path):
        try:
            conn = sqlite3.connect(db_path, timeout=5.0)
            try:
                cur = conn.cursor()
                cur.execute(
                    "SELECT key, updated_ts, value_json FROM bot_state "
                    "WHERE key IN ('admin:trading_paused', 'circuit_breaker:global', 'binance_square:rate_limit', 'lease:runtime:live-loop', 'runtime:live-loop')"
                )
                for k, up_ts, v in cur.fetchall():
                    if not v:
                        continue
                    data = json.loads(v)
                    if k == "admin:trading_paused":
                        admin_paused = bool(data.get("paused", False))
                    elif k == "circuit_breaker:global":
                        cb_state = {
                            "status": str(data.get("status", "NORMAL")),
                            "paused": bool(data.get("paused", False)),
                            "drawdown": round(float(data.get("drawdown", 0.0)) * 100.0, 2),
                            "reason": str(data.get("reason", "ok")),
                        }
                    elif k == "binance_square:rate_limit":
                        now_t = time.time()
                        h_ts = [t for t in data.get("hourly_timestamps", []) if now_t - float(t) < 3600.0]
                        square_state["last_post_ts"] = float(data.get("last_post_ts", 0.0))
                        square_state["hourly_count"] = len(h_ts)
                        square_state["restricted"] = float(data.get("restriction_until_ts", 0.0)) > now_t
                    elif k in {"lease:runtime:live-loop", "runtime:live-loop"}:
                        exp = float(data.get("expires_at", 0.0) or 0.0)
                        if exp > time.time():
                            lease_alive = True
                        elif up_ts:
                            try:
                                dt_u = datetime.fromisoformat(str(up_ts).replace("Z", "+00:00"))
                                if dt_u.tzinfo is None:
                                    dt_u = dt_u.replace(tzinfo=timezone.utc)
                                if (datetime.now(timezone.utc) - dt_u).total_seconds() < 900.0:
                                    lease_alive = True
                            except Exception:
                                pass

                cur.execute(
                    "SELECT payload_json, ts FROM events WHERE mode='binance_square' AND event='binance_square_published' ORDER BY id DESC LIMIT 1"
                )
                sq_row = cur.fetchone()
                if sq_row and sq_row[0]:
                    sq_p = json.loads(sq_row[0])
                    api_d = (sq_p.get("api_response") or {}).get("data") or {}
                    square_state["last_post_id"] = str(sq_p.get("post_id") or api_d.get("id") or "")
                    square_state["last_link"] = str(sq_p.get("share_link") or api_d.get("shareLink") or "")
                    square_state["last_published_iso"] = sq_row[1]

                cur.execute(
                    "SELECT id, ts, mode, symbol, event, payload_json FROM events ORDER BY id DESC LIMIT 20"
                )
                for eid, ets, emode, esym, eev, epay in cur.fetchall():
                    p = json.loads(epay) if epay else {}
                    detail = p.get("reason") or p.get("post_id") or p.get("status") or p.get("message") or ""
                    recent_events.append(
                        {
                            "id": eid,
                            "ts": ets,
                            "mode": emode,
                            "symbol": esym,
                            "event": eev,
                            "detail": str(detail)[:100],
                        }
                    )
            finally:
                conn.close()
        except Exception:
            pass

    shadow = ShadowTracker(db_path).get_summary()
    shadow_trades_recent: list[dict[str, Any]] = []
    if os.path.exists(db_path):
        try:
            conn = sqlite3.connect(db_path, timeout=5.0)
            try:
                cur = conn.cursor()
                cur.execute(
                    "SELECT symbol, strategy_mode, entry_ts, entry_price, stop_price, take_price, status, net_pnl_pct, close_reason FROM shadow_trades ORDER BY id DESC LIMIT 10"
                )
                for r in cur.fetchall():
                    shadow_trades_recent.append(
                        {
                            "symbol": r[0],
                            "strategy": r[1],
                            "entry_ts": r[2],
                            "entry": r[3],
                            "stop": r[4],
                            "take": r[5],
                            "status": r[6],
                            "net_pnl_pct": r[7],
                            "close_reason": r[8],
                        }
                    )
            finally:
                conn.close()
        except Exception:
            pass

    log_lines: list[str] = []
    if os.path.exists(cfg.log_file):
        try:
            with open(cfg.log_file, "r", encoding="utf-8", errors="replace") as lf:
                all_l = lf.readlines()
                log_lines = [ln.rstrip() for ln in all_l[-25:]]
        except Exception:
            pass

    bal_pack = _fetch_cached_balances(cfg)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "wallet": bal_pack,
        "governance": {
            "admin_paused": admin_paused,
            "circuit_breaker": cb_state,
            "live_loop_active": lease_alive,
            "prefer_maker_entries": bool(getattr(cfg, "prefer_maker_entries", True)),
            "auto_tune_hours": int(getattr(cfg, "auto_tune_interval_hours", 168)),
        },
        "square": square_state,
        "shadow": {**shadow, "recent": shadow_trades_recent},
        "events": recent_events,
        "logs": log_lines,
    }


def build_fehu_radar(cfg: BotConfig, force: bool = False) -> dict[str, Any]:
    now = time.time()
    with _CACHE_LOCK:
        if not force and _RADAR_CACHE["data"] is not None and (now - float(_RADAR_CACHE["ts"])) < 45.0:
            return _RADAR_CACHE["data"]

    crypto_rows: list[dict[str, Any]] = []
    b_data = BinanceDataClient(cfg)
    for sym in cfg.symbols_to_trade:
        try:
            df = b_data.get_klines(sym, "4h", 220)
            closed = df.iloc[:-1].copy()
            price = float(closed["close"].iloc[-1])
            rsi_v = float(rsi(closed["close"].astype(float), 14).iloc[-1])
            atr_v = float(atr(closed["high"].astype(float), closed["low"].astype(float), closed["close"].astype(float), 14).iloc[-1])
            atr_pct = (atr_v / price) * 100.0 if price > 0 else 0.0
            reg = classify_market(closed, cfg)
            crypto_rows.append(
                {
                    "symbol": sym,
                    "sector": "Binance Spot",
                    "price": round(price, 4 if price < 10 else 2),
                    "regime": reg.name,
                    "rsi14": round(rsi_v, 1),
                    "atr_pct": round(atr_pct, 2),
                }
            )
        except Exception as exc:
            crypto_rows.append({"symbol": sym, "sector": "Binance Spot", "error": str(exc)})

    eq_rows: list[dict[str, Any]] = []
    yf_eng = YFinanceDataEngine()
    for ticker in cfg.ibkr_symbols_list:
        try:
            df_eq = yf_eng.get_klines(ticker, interval="1h", limit=120)
            if df_eq is not None and len(df_eq) >= 30:
                px = float(df_eq["close"].iloc[-1])
                rsi_eq = float(rsi(df_eq["close"].astype(float), 14).iloc[-1])
                reg_eq = classify_market(df_eq, cfg)
                eq_rows.append(
                    {
                        "symbol": ticker,
                        "sector": "Wall Street / IBKR",
                        "price": round(px, 2),
                        "regime": reg_eq.name,
                        "rsi14": round(rsi_eq, 1),
                    }
                )
        except Exception as exc:
            eq_rows.append({"symbol": ticker, "sector": "Wall Street / IBKR", "error": str(exc)})

    res = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "crypto": crypto_rows,
        "equities": eq_rows,
    }
    with _CACHE_LOCK:
        _RADAR_CACHE["ts"] = now
        _RADAR_CACHE["data"] = res
    return res


def execute_fehu_action(cfg: BotConfig, payload: dict[str, Any]) -> dict[str, Any]:
    action = str(payload.get("action", "")).strip().lower()
    db_path = cfg.event_db_path

    if action in {"pause", "resume"}:
        paused = action == "pause"
        conn = sqlite3.connect(db_path, timeout=5.0)
        try:
            with conn:
                conn.execute("CREATE TABLE IF NOT EXISTS bot_state (key TEXT PRIMARY KEY, updated_ts TEXT, value_json TEXT)")
                conn.execute(
                    """
                    INSERT INTO bot_state (key, updated_ts, value_json)
                    VALUES ('admin:trading_paused', ?, ?)
                    ON CONFLICT(key) DO UPDATE SET updated_ts=EXCLUDED.updated_ts, value_json=EXCLUDED.value_json
                    """,
                    (datetime.now(timezone.utc).isoformat(), json.dumps({"paused": paused, "ts": time.time()})),
                )
        finally:
            conn.close()
        return {"ok": True, "action": action, "paused": paused, "message": "Operativa pausada." if paused else "Operativa reanudada."}

    if action == "reset_circuit_breaker":
        conn = sqlite3.connect(db_path, timeout=5.0)
        try:
            with conn:
                conn.execute("CREATE TABLE IF NOT EXISTS bot_state (key TEXT PRIMARY KEY, updated_ts TEXT, value_json TEXT)")
                conn.execute(
                    """
                    INSERT INTO bot_state (key, updated_ts, value_json)
                    VALUES ('circuit_breaker:global', ?, ?)
                    ON CONFLICT(key) DO UPDATE SET updated_ts=EXCLUDED.updated_ts, value_json=EXCLUDED.value_json
                    """,
                    (
                        datetime.now(timezone.utc).isoformat(),
                        json.dumps({"status": "NORMAL", "paused": False, "drawdown": 0.0, "reason": "manual_reset", "timestamp": time.time()}),
                    ),
                )
        finally:
            conn.close()
        return {"ok": True, "action": action, "message": "Cerrojo global restablecido a NORMAL."}

    if action == "earn_sweep":
        exec_c = BinanceExecutionClient(cfg)
        em = build_earn_manager(cfg, exec_c.client)
        if em is None:
            return {"ok": False, "message": "Earn deshabilitado o en modo testnet."}
        em._last_sweep = None
        res = em.sweep_cycle()
        with _CACHE_LOCK:
            _OVERVIEW_BAL_CACHE["ts"] = 0.0
        return {"ok": True, "action": action, "result": res, "message": f"Earn Sweep ejecutado ({len(res.get('moves', []))} movimientos)."}

    if action in {"square_preview", "square_publish"}:
        btc = HighROIScreener.get_btc_macro()
        movers = HighROIScreener.get_top_movers(top_n=4)
        sent = HuggingFaceSentimentEngine().fetch_latest_sentiment()
        raw_post = BinanceSquareContentGenerator.generate_macro_market_report(
            btc_price=float(btc.get("price", 60000.0)),
            btc_change_pct=float(btc.get("change_pct", 0.0)),
            top_gainers=movers,
            sentiment_label=str(sent.get("label", "Neutral")),
            sentiment_score=float(sent.get("score", 0.0)),
        )
        compliant = enforce_square_community_compliance(raw_post)
        if action == "square_preview":
            return {"ok": True, "action": action, "preview": compliant, "chars": len(compliant)}
        pub = BinanceSquarePublisher(cfg)
        sent_ok = pub.publish(compliant, symbol="BTCUSDT", metadata={"source": "fehu_control_app"})
        return {
            "ok": sent_ok,
            "action": action,
            "preview": compliant,
            "message": "Publicado en Binance Square con éxito." if sent_ok else "Bloqueado por rate-limiter o configuración.",
        }

    if action == "telegram_audit":
        script_path = Path(__file__).resolve().parent.parent / "scripts" / "daily_market_open_audit.py"
        proc = subprocess.run(
            [sys.executable, str(script_path), "--send-telegram"],
            capture_output=True,
            text=True,
            timeout=45,
        )
        return {
            "ok": proc.returncode == 0,
            "action": action,
            "message": "Auditoría multimercado enviada a Telegram." if proc.returncode == 0 else f"Error ({proc.returncode})",
        }

    if action == "simulate_cash_carry":
        from bot.binance_yield_alpha import CashAndCarryEngine
        cc = CashAndCarryEngine(cfg)
        sym = str(payload.get("symbol") or "").strip().upper()
        if not sym:
            opps = cc.scan_opportunities()
            sym = opps[0]["symbol"] if opps else "BTCUSDT"
        res = cc.open_delta_neutral(sym, total_capital_usdt=float(payload.get("capital_usdt", 50.0)), dry_run=True)
        with _CACHE_LOCK:
            _ALPHA_CACHE["ts"] = 0.0
        if res.get("ok"):
            return {
                "ok": True,
                "action": action,
                "result": res,
                "message": f"Cobertura 1x simulada en {res['symbol']} ({res['effective_capital_apy_pct']}% APY neto est., BE {res['breakeven_days']}d).",
            }
        return {"ok": False, "action": action, "message": f"No se pudo abrir Cash-and-Carry: {res.get('reason')}"}

    if action == "ibkr_sgov_sweep_preview":
        from bot.ibkr_client import IBKRClient
        ib_c = IBKRClient(cfg)
        res = ib_c.sweep_idle_cash_to_treasury(dry_run=True)
        msg = (
            f"IBKR {res.get('etf')}: asignables ${res.get('allocated_usd')} ({res.get('qty')} uds @ ${res.get('price_ref')}, ~{res.get('est_apy_pct')}% USD)."
            if res.get("ok")
            else f"IBKR Treasury Sweep: {res.get('reason')}"
        )
        return {"ok": bool(res.get("ok")), "action": action, "result": res, "message": msg}

    if action == "alpaca_sgov_sweep_preview":
        from bot.alpaca_client import AlpacaCloudBroker
        alp = AlpacaCloudBroker(cfg)
        res = alp.sweep_cash_to_sgov(dry_run=True)
        msg = (
            f"Alpaca Cloud SGOV listo ({res.get('order_type')}, modo {res.get('mode')})."
            if res.get("ok")
            else f"Alpaca SGOV: {res.get('reason')}"
        )
        return {"ok": bool(res.get("ok")), "action": action, "result": res, "message": msg}

    return {"ok": False, "message": f"Acción desconocida: {action}"}


def build_fehu_alpha_suite(cfg: BotConfig, force: bool = False) -> dict[str, Any]:
    now = time.time()
    with _CACHE_LOCK:
        if not force and _ALPHA_CACHE["data"] is not None and (now - float(_ALPHA_CACHE["ts"])) < 90.0:
            return _ALPHA_CACHE["data"]

    from bot.alpaca_client import AlpacaCloudBroker
    from bot.binance_yield_alpha import CashAndCarryEngine, DualInvestmentScanner, StablecoinZeroFeeRouter
    from bot.darwinex_tracker import CapitalScalingAuditor
    from bot.ibkr_client import IBKRClient
    from bot.institutional_oracles import InstitutionalOracleHub

    oracle_hub = InstitutionalOracleHub(ttl_seconds=120.0)
    oracle_snap = oracle_hub.snapshot(cfg.symbols_to_trade, force=force)
    gate_ok, gate_scale, gate_reason = oracle_hub.evaluate_entry_gate("BTCUSDT", snap=oracle_snap)

    cc_engine = CashAndCarryEngine(cfg)
    carry_opps = cc_engine.scan_opportunities(cfg.symbols_to_trade)
    carry_positions = cc_engine.list_positions()
    stable_rails = StablecoinZeroFeeRouter.analyze_stablecoin_rails("BTC")
    dual_yields = DualInvestmentScanner.scan_best_dual_yields(cfg)

    ib_client = IBKRClient(cfg)
    sgov_preview = ib_client.sweep_idle_cash_to_treasury(dry_run=True)
    wheel_rows = ib_client.evaluate_wheel_candidates(["SPY", "QQQ", "AAPL", "NVDA"])
    micro_futures = [
        IBKRClient.build_micro_future_spec("MES"),
        IBKRClient.build_micro_future_spec("MNQ"),
        IBKRClient.build_micro_future_spec("MGC"),
    ]

    alpaca_status = AlpacaCloudBroker(cfg).get_account_status()
    bal_pack = _fetch_cached_balances(cfg)
    scaling = CapitalScalingAuditor(cfg).evaluate_readiness(current_equity_usd=float(bal_pack.get("total_usdt_est", 0.0)))

    payload = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "entry_gate": {"allowed": gate_ok, "size_multiplier": gate_scale, "reason": gate_reason},
        "oracles": oracle_snap,
        "binance_alpha": {
            "cash_and_carry": carry_opps,
            "open_carry_positions": carry_positions,
            "stablecoin_rails": stable_rails,
            "dual_investment": dual_yields,
        },
        "ibkr_pro": {
            "treasury_sweep": sgov_preview,
            "wheel_options": wheel_rows,
            "micro_futures": micro_futures,
            "flex_configured": bool(cfg.ibkr_flex_token and cfg.ibkr_flex_query_id),
        },
        "alpaca_cloud": alpaca_status,
        "scaling": scaling,
    }
    with _CACHE_LOCK:
        _ALPHA_CACHE["ts"] = now
        _ALPHA_CACHE["data"] = payload
    return payload


FEHU_APP_HTML = r"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0b0f17">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<link rel="manifest" href="/manifest.webmanifest">
<link rel="icon" type="image/svg+xml" href="/fehu-icon.svg">
<link rel="apple-touch-icon" href="/fehu-icon.svg">
<title>Proyecto Fehu (ᚠ) · Control Cuantitativo</title>
<style>
  :root {
    --bg: #0b0f17;
    --surface: #121826;
    --surface2: #182032;
    --border: #243047;
    --txt: #f1f5f9;
    --muted: #94a3b8;
    --gold: #e5b84b;
    --green: #10b981;
    --red: #ef4444;
    --amber: #f59e0b;
    --blue: #38bdf8;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    background: var(--bg);
    color: var(--txt);
    font-family: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
    -webkit-font-smoothing: antialiased;
  }
  .topbar {
    position: sticky; top: 0; z-index: 30;
    background: rgba(11, 15, 23, 0.92);
    backdrop-filter: blur(12px);
    border-bottom: 1px solid var(--border);
    padding: 14px 20px;
    display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap;
  }
  .brand { display: flex; align-items: center; gap: 12px; }
  .rune {
    width: 38px; height: 38px; border-radius: 10px;
    background: linear-gradient(135deg, #1a2336, #0f1522);
    border: 1px solid rgba(229, 184, 75, 0.4);
    display: grid; place-items: center;
    color: var(--gold); font-size: 20px; font-weight: 700;
  }
  .brand h1 { margin: 0; font-size: 16px; font-weight: 700; letter-spacing: 0.2px; }
  .brand .sub { color: var(--muted); font-size: 12px; }
  .top-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .badge {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 5px 11px; border-radius: 999px; font-size: 12px; font-weight: 600;
    border: 1px solid var(--border); background: var(--surface);
  }
  .badge.ok { color: var(--green); border-color: rgba(16,185,129,0.35); background: rgba(16,185,129,0.08); }
  .badge.warn { color: var(--amber); border-color: rgba(245,158,11,0.35); background: rgba(245,158,11,0.08); }
  .badge.err { color: var(--red); border-color: rgba(239,68,68,0.35); background: rgba(239,68,68,0.08); }
  .container { max-width: 1320px; margin: 0 auto; padding: 18px 20px 48px; }

  .kpi-grid {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
    gap: 12px; margin-bottom: 18px;
  }
  .kpi {
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 14px; padding: 15px 16px;
  }
  .kpi .lbl { color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: 0.5px; }
  .kpi .val { font-size: 24px; font-weight: 700; margin: 6px 0 4px; font-variant-numeric: tabular-nums; }
  .kpi .hint { color: var(--muted); font-size: 12px; }

  .controls-bar {
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 14px; padding: 14px 16px; margin-bottom: 18px;
    display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 10px;
  }
  .btn-group { display: flex; flex-wrap: wrap; gap: 8px; }
  button {
    cursor: pointer; border: 1px solid var(--border); background: var(--surface2);
    color: var(--txt); padding: 9px 14px; border-radius: 10px; font-size: 13px; font-weight: 600;
    transition: all 0.15s ease; display: inline-flex; align-items: center; gap: 6px;
  }
  button:hover { border-color: var(--gold); transform: translateY(-1px); }
  button:disabled { opacity: 0.5; cursor: wait; transform: none; }
  button.primary { background: rgba(229,184,75,0.14); border-color: rgba(229,184,75,0.5); color: var(--gold); }
  button.success { background: rgba(16,185,129,0.14); border-color: rgba(16,185,129,0.45); color: var(--green); }
  button.danger { background: rgba(239,68,68,0.14); border-color: rgba(239,68,68,0.45); color: var(--red); }

  .toast {
    display: none; margin-bottom: 16px; padding: 11px 15px; border-radius: 10px;
    border: 1px solid var(--gold); background: rgba(229,184,75,0.1); color: var(--txt); font-size: 13px;
  }

  .tabs { display: flex; gap: 6px; margin-bottom: 16px; overflow-x: auto; padding-bottom: 4px; }
  .tab {
    padding: 8px 14px; border-radius: 10px; font-size: 13px; font-weight: 600;
    background: transparent; border: 1px solid transparent; color: var(--muted);
  }
  .tab.active { background: var(--surface); border-color: var(--border); color: var(--txt); }
  .panel { display: none; }
  .panel.active { display: block; }

  .grid-2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(360px, 1fr)); gap: 14px; }
  .card {
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 14px; padding: 16px 18px; margin-bottom: 14px;
  }
  .card h2 { margin: 0 0 12px; font-size: 14px; font-weight: 700; display: flex; justify-content: space-between; align-items: center; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; font-variant-numeric: tabular-nums; }
  th, td { text-align: left; padding: 8px 6px; border-bottom: 1px solid rgba(36,48,71,0.65); }
  th { color: var(--muted); font-size: 11px; text-transform: uppercase; letter-spacing: 0.4px; }
  tr:last-child td { border-bottom: none; }
  .tag { padding: 3px 8px; border-radius: 6px; font-size: 11px; font-weight: 600; }
  .tag.bull { background: rgba(16,185,129,0.14); color: var(--green); }
  .tag.bear { background: rgba(239,68,68,0.12); color: #f87171; }
  .tag.range { background: rgba(56,189,248,0.14); color: var(--blue); }
  pre.logbox {
    background: #070a10; border: 1px solid var(--border); border-radius: 10px;
    padding: 12px; font-size: 12px; color: #cbd5e1; overflow-x: auto; max-height: 360px;
    line-height: 1.45; margin: 0;
  }
  textarea.sqbox {
    width: 100%; min-height: 180px; background: #070a10; color: var(--txt);
    border: 1px solid var(--border); border-radius: 10px; padding: 12px; font-family: inherit; font-size: 13px;
    margin-top: 10px;
  }
  @media (max-width: 640px) {
    .grid-2 { grid-template-columns: 1fr; }
    .kpi .val { font-size: 20px; }
  }
</style>
</head>
<body>
<div class="topbar">
  <div class="brand">
    <div class="rune">ᚠ</div>
    <div>
      <h1>Proyecto Fehu · Centro de Control</h1>
      <div class="sub" id="lastSync">Sincronizando telemetría en vivo…</div>
    </div>
  </div>
  <div class="top-actions">
    <span class="badge" id="loopBadge">Loop: …</span>
    <span class="badge" id="govBadge">Operativa: …</span>
    <span class="badge" id="cbBadge">Cerrojo: …</span>
    <button id="installBtn" class="primary" style="display:none;">📲 Instalar App</button>
  </div>
</div>

<div class="container">
  <div class="toast" id="toast"></div>

  <div class="kpi-grid">
    <div class="kpi">
      <div class="lbl">Capital Estimado (Spot + Earn)</div>
      <div class="val" id="kpiEquity">—</div>
      <div class="hint" id="kpiEarn">Simple Earn: —</div>
    </div>
    <div class="kpi">
      <div class="lbl">Shadow Tracker (Expectativa)</div>
      <div class="val" id="kpiShadowWr">—</div>
      <div class="hint" id="kpiShadowSub">0 abiertas · 0 cerradas</div>
    </div>
    <div class="kpi">
      <div class="lbl">Binance Square OpenAPI</div>
      <div class="val" id="kpiSquare">—</div>
      <div class="hint" id="kpiSquareSub">Último envío: —</div>
    </div>
    <div class="kpi">
      <div class="lbl">Ejecución &amp; Riesgo</div>
      <div class="val" id="kpiMaker">LIMIT_MAKER</div>
      <div class="hint" id="kpiTune">Walk-Forward OOS · Auto-Tune 168h</div>
    </div>
  </div>

  <div class="controls-bar">
    <div style="font-size:13px;font-weight:600;color:var(--muted);">Mandos Operativos Directos:</div>
    <div class="btn-group">
      <button id="btnPause" onclick="runAction('pause')" class="danger">⏸️ Pausar Entradas</button>
      <button id="btnResume" onclick="runAction('resume')" class="success">▶️ Reanudar Operativa</button>
      <button onclick="runAction('earn_sweep')">🏦 Ejecutar Earn Sweep</button>
      <button onclick="runAction('telegram_audit')">📨 Enviar Auditoría a Telegram</button>
      <button onclick="runAction('reset_circuit_breaker')">🛡️ Reset Cerrojo</button>
      <button onclick="refreshAll(true)" class="primary">🔄 Actualizar Ahora</button>
    </div>
  </div>

  <div class="tabs">
    <button class="tab active" onclick="switchTab('radar', this)">📡 Radar Multimercado (14 Activos)</button>
    <button class="tab" onclick="switchTab('alpha', this)">🧠 Oráculos &amp; Arbitraje Cripto</button>
    <button class="tab" onclick="switchTab('brokers', this)">🌎 Brokers Pro (IBKR · Alpaca · Darwinex)</button>
    <button class="tab" onclick="switchTab('keys', this)">🔐 Llaves &amp; Autonomía</button>
    <button class="tab" onclick="switchTab('wallet', this)">💼 Cartera &amp; Shadow Tracker</button>
    <button class="tab" onclick="switchTab('square', this)">🏛️ Binance Square Studio</button>
    <button class="tab" onclick="switchTab('logs', this)">📜 Eventos &amp; Logs en Vivo</button>
  </div>

  <div id="tab-radar" class="panel active">
    <div class="grid-2">
      <div class="card">
        <h2><span>Criptoactivos Binance Spot (4h)</span><span class="sub" id="radarTime" style="font-size:11px;color:var(--muted);"></span></h2>
        <table>
          <thead><tr><th>Par</th><th>Precio</th><th>Régimen</th><th>RSI 14</th><th>ATR %</th></tr></thead>
          <tbody id="tblCrypto"><tr><td colspan="5" style="color:var(--muted);">Cargando radar cripto…</td></tr></tbody>
        </table>
      </div>
      <div class="card">
        <h2><span>Wall Street · Acciones &amp; ETFs (1h)</span><span style="font-size:11px;color:var(--muted);">yfinance / IBKR</span></h2>
        <table>
          <thead><tr><th>Ticker</th><th>Precio</th><th>Régimen</th><th>RSI 14</th></tr></thead>
          <tbody id="tblEquities"><tr><td colspan="4" style="color:var(--muted);">Cargando bolsa EE. UU.…</td></tr></tbody>
        </table>
      </div>
    </div>
  </div>

  <div id="tab-wallet" class="panel">
    <div class="grid-2">
      <div class="card">
        <h2>Saldos Reales en Binance</h2>
        <table>
          <thead><tr><th>Activo</th><th>Libre</th><th>Bloqueado</th><th>Valor Est. (USD)</th></tr></thead>
          <tbody id="tblBalances"></tbody>
        </table>
      </div>
      <div class="card">
        <h2>Historial Shadow Tracker (Tiempo Real)</h2>
        <table>
          <thead><tr><th>Par</th><th>Estrategia</th><th>Entrada</th><th>Estado</th><th>PnL Neto</th></tr></thead>
          <tbody id="tblShadow"></tbody>
        </table>
      </div>
    </div>
  </div>

  <div id="tab-square" class="panel">
    <div class="card">
      <h2>
        <span>Generador y Publicador Editorial — Binance Square</span>
        <span id="sqLinkWrap" style="font-size:12px;"></span>
      </h2>
      <div class="btn-group">
        <button onclick="runAction('square_preview')" class="primary">👁️ Generar Borrador (Dry-Run)</button>
        <button onclick="runAction('square_publish')" class="success">🚀 Publicar Ahora en Binance Square</button>
      </div>
      <textarea id="sqPreviewBox" class="sqbox" readonly placeholder="Haz clic en 'Generar Borrador (Dry-Run)' para previsualizar el análisis macro actual con cumplimiento 220094/220095/30023 verificado…"></textarea>
    </div>
  </div>

  <div id="tab-logs" class="panel">
    <div class="grid-2">
      <div class="card">
        <h2>Últimos Eventos en SQLite</h2>
        <table>
          <thead><tr><th>Hora UTC</th><th>Símbolo</th><th>Evento</th><th>Detalle</th></tr></thead>
          <tbody id="tblEvents"></tbody>
        </table>
      </div>
      <div class="card">
        <h2><span>Consola en Vivo (bot.log)</span></h2>
        <pre class="logbox" id="logBox">Cargando registros…</pre>
      </div>
    </div>
  </div>

  <div id="tab-alpha" class="panel">
    <div class="grid-2">
      <div class="card">
        <h2><span>Oráculos Deribit (DVOL &amp; Options Skew) + Macro</span><span id="gatePill" class="tag bull">EVALUANDO</span></h2>
        <table>
          <tbody id="tblOracles"><tr><td style="color:var(--muted);">Consultando Deribit, Bybit, Hyperliquid y VIX…</td></tr></tbody>
        </table>
      </div>
      <div class="card">
        <h2>
          <span>Binance Cash-and-Carry 1x (Delta-Neutral)</span>
          <button onclick="runAction('simulate_cash_carry')" class="primary" style="padding:5px 10px;font-size:11px;">⚡ Simular Cobertura Top</button>
        </h2>
        <table>
          <thead><tr><th>Par</th><th>Funding 8h</th><th>APY 1x Neto</th><th>Break-Even</th></tr></thead>
          <tbody id="tblCarry"><tr><td colspan="4" style="color:var(--muted);">Calculando arbitraje Spot + Perp…</td></tr></tbody>
        </table>
      </div>
      <div class="card">
        <h2>Ruteo 0% Comisión Maker (USDC / FDUSD) &amp; Paridad</h2>
        <table>
          <thead><tr><th>Ruta / Par</th><th>Spread (bps)</th><th>Fee Maker</th><th>Costo Total</th></tr></thead>
          <tbody id="tblZeroFee"></tbody>
        </table>
      </div>
      <div class="card">
        <h2>Probabilidades Macro en Vivo (Polymarket) &amp; Coberturas</h2>
        <table>
          <thead><tr><th>Catalizador / Posición</th><th>Métrica</th></tr></thead>
          <tbody id="tblPoly"></tbody>
        </table>
      </div>
    </div>
  </div>

  <div id="tab-brokers" class="panel">
    <div class="grid-2">
      <div class="card">
        <h2>
          <span>IBKR · Opciones 'The Wheel' (18-Delta) &amp; SGOV</span>
          <button onclick="runAction('ibkr_sgov_sweep_preview')" class="primary" style="padding:5px 10px;font-size:11px;">🏦 Test Barrido SGOV</button>
        </h2>
        <table>
          <thead><tr><th>Ticker</th><th>Spot</th><th>Estrategia</th><th>Strike 18Δ</th><th>Prima Anual Est.</th></tr></thead>
          <tbody id="tblWheel"><tr><td colspan="5" style="color:var(--muted);">Evaluando volatilidad implícita…</td></tr></tbody>
        </table>
      </div>
      <div class="card">
        <h2>
          <span>Alpaca Cloud ($0 Fee) &amp; Micro-Futuros CME (23h/5d)</span>
          <button onclick="runAction('alpaca_sgov_sweep_preview')" style="padding:5px 10px;font-size:11px;">☁️ Test Alpaca SGOV</button>
        </h2>
        <table>
          <tbody id="tblAlpacaFutures"></tbody>
        </table>
      </div>
      <div class="card">
        <h2>Escalado Institucional: Darwinex (VaR 95%) &amp; Binance Lead Trader</h2>
        <table>
          <tbody id="tblScaling"></tbody>
        </table>
      </div>
      <div class="card">
        <h2>Proyección de Comisiones de Éxito (Capital de Terceros)</h2>
        <table>
          <thead><tr><th>Vehículo / Nivel AUM</th><th>Ingreso Mensual Est.</th></tr></thead>
          <tbody id="tblProjections"></tbody>
        </table>
      </div>
    </div>
  </div>

  <div id="tab-keys" class="panel">
    <div class="grid-2">
      <div class="card">
        <h2>
          <span>Estado de Rieles Autónomos (Sin exponer secretos)</span>
          <button onclick="verifyConnectionsNow()" style="padding:5px 10px;font-size:11px;">🔌 Probar Conexiones</button>
        </h2>
        <table>
          <thead><tr><th>Plataforma / Motor</th><th>Estado</th><th>Modo Autónomo</th></tr></thead>
          <tbody id="tblRails"><tr><td colspan="3" style="color:var(--muted);">Verificando rieles…</td></tr></tbody>
        </table>
        <div id="verifyOutput" style="margin-top:10px;font-size:12px;color:var(--muted);"></div>
      </div>

      <div class="card">
        <h2>Conectar Llaves Faltantes Directo a .env (Solo 127.0.0.1)</h2>
        <div style="font-size:12px;color:var(--muted);margin-bottom:12px;line-height:1.5;">
          Tus llaves de <b>Binance, Square, Telegram y Oráculos Deribit</b> ya están activas. Aquí puedes conectar <b>Alpaca Markets</b> (<a href="https://app.alpaca.markets/signup" target="_blank" style="color:var(--gold);">obtener llaves gratis Paper/Live ↗</a>) e <b>IBKR</b> sin pegarlas en ningún chat: se guardan cifradas en tu <code>.env</code> local y el bot empieza a operar Bolsa EE. UU. solo.
        </div>
        <div style="display:grid;gap:9px;font-size:13px;">
          <label><b>Alpaca Markets API Key:</b>
            <input id="inpAlpKey" type="password" autocomplete="off" placeholder="PK... o AK... (dejar vacío para conservar actual)" style="width:100%;margin-top:4px;padding:8px 10px;border-radius:8px;border:1px solid var(--border);background:#070a10;color:var(--txt);">
          </label>
          <label><b>Alpaca Markets Secret Key:</b>
            <input id="inpAlpSec" type="password" autocomplete="off" placeholder="Secret Key oculta (dejar vacío para conservar actual)" style="width:100%;margin-top:4px;padding:8px 10px;border-radius:8px;border:1px solid var(--border);background:#070a10;color:var(--txt);">
          </label>
          <div style="display:flex;gap:12px;flex-wrap:wrap;align-items:center;">
            <label style="display:flex;align-items:center;gap:6px;"><input id="chkAlpEnabled" type="checkbox" checked> Activar Alpaca Autónomo</label>
            <label style="display:flex;align-items:center;gap:6px;"><input id="chkAlpPaper" type="checkbox" checked> Modo Paper Trading (desmarca para Dinero Real)</label>
          </div>
          <hr style="border:none;border-top:1px solid var(--border);width:100%;margin:4px 0;">
          <div style="display:flex;gap:12px;flex-wrap:wrap;align-items:center;">
            <label style="display:flex;align-items:center;gap:6px;"><input id="chkIbkrEnabled" type="checkbox"> Activar IBKR (TWS/Gateway)</label>
            <label>Puerto:
              <select id="selIbkrPort" style="padding:5px 8px;border-radius:6px;border:1px solid var(--border);background:#070a10;color:var(--txt);">
                <option value="4002">4002 (Gateway Paper)</option>
                <option value="7497">7497 (TWS Paper)</option>
                <option value="4001">4001 (Gateway Real)</option>
                <option value="7496">7496 (TWS Real)</option>
              </select>
            </label>
          </div>
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;">
            <label><b>IBKR Flex Token (Opcional):</b>
              <input id="inpFlexTok" type="password" autocomplete="off" placeholder="Token HTTPS sin TWS" style="width:100%;margin-top:4px;padding:8px 10px;border-radius:8px;border:1px solid var(--border);background:#070a10;color:var(--txt);">
            </label>
            <label><b>IBKR Flex Query ID:</b>
              <input id="inpFlexQid" type="text" autocomplete="off" placeholder="Ej. 948123" style="width:100%;margin-top:4px;padding:8px 10px;border-radius:8px;border:1px solid var(--border);background:#070a10;color:var(--txt);">
            </label>
          </div>
          <div class="btn-group" style="margin-top:6px;">
            <button id="btnSaveCreds" onclick="saveCredentialsLocal()" class="success">💾 Guardar en .env y Activar Autonomía</button>
          </div>
        </div>
      </div>
    </div>
  </div>
</div>

<script>
let deferredPrompt = null;
if ('serviceWorker' in navigator) {
  navigator.serviceWorker.register('/sw.js').catch(() => {});
}
window.addEventListener('beforeinstallprompt', (e) => {
  e.preventDefault();
  deferredPrompt = e;
  const btn = document.getElementById('installBtn');
  btn.style.display = 'inline-flex';
  btn.onclick = async () => {
    if (!deferredPrompt) return;
    deferredPrompt.prompt();
    await deferredPrompt.userChoice;
    deferredPrompt = null;
    btn.style.display = 'none';
  };
});

function switchTab(name, btn) {
  document.querySelectorAll('.panel').forEach(p => p.classList.remove('active'));
  document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
  document.getElementById('tab-' + name).classList.add('active');
  btn.classList.add('active');
}

function showToast(msg) {
  const t = document.getElementById('toast');
  t.textContent = msg;
  t.style.display = 'block';
  setTimeout(() => { t.style.display = 'none'; }, 5500);
}

function regimeTag(r) {
  if (!r) return '<span class="tag">—</span>';
  if (r.includes('bull')) return '<span class="tag bull">ALCISTA</span>';
  if (r.includes('bear')) return '<span class="tag bear">BAJISTA</span>';
  return '<span class="tag range">RANGO</span>';
}

async function loadOverview() {
  const r = await fetch('/api/fehu/overview');
  const d = await r.json();
  document.getElementById('lastSync').textContent = 'Actualizado: ' + new Date(d.generated_at).toLocaleTimeString();

  const g = d.governance;
  const loopEl = document.getElementById('loopBadge');
  loopEl.textContent = g.live_loop_active ? '● Live-Loop 24/7' : '○ Loop en espera';
  loopEl.className = 'badge ' + (g.live_loop_active ? 'ok' : 'warn');

  const govEl = document.getElementById('govBadge');
  govEl.textContent = g.admin_paused ? '⏸ PAUSADO' : '🟢 ACTIVO';
  govEl.className = 'badge ' + (g.admin_paused ? 'warn' : 'ok');

  const cbEl = document.getElementById('cbBadge');
  cbEl.textContent = 'Cerrojo: ' + g.circuit_breaker.status;
  cbEl.className = 'badge ' + (g.circuit_breaker.paused ? 'err' : 'ok');

  document.getElementById('kpiEquity').textContent = '$' + Number(d.wallet.total_usdt_est || 0).toFixed(2) + ' USD';
  document.getElementById('kpiEarn').textContent = `Simple Earn: $${Number(d.wallet.earn.usdt_flexible || 0).toFixed(2)} (${d.wallet.earn.apr_pct || 0}% APR)`;

  const sh = d.shadow;
  document.getElementById('kpiShadowWr').textContent = sh.win_rate_pct !== null ? (sh.win_rate_pct.toFixed(1) + '% WR') : 'En observación';
  document.getElementById('kpiShadowSub').textContent = `${sh.open_count} abiertas · ${sh.closed_count} cerradas · PF: ${sh.profit_factor ?? 'n/d'}`;

  const sq = d.square;
  document.getElementById('kpiSquare').textContent = sq.restricted ? 'Cuarentena' : `${sq.hourly_count}/2 hora`;
  document.getElementById('kpiSquareSub').textContent = sq.last_post_id ? `Último ID: ${sq.last_post_id}` : 'Listo para publicar';
  if (sq.last_link) {
    document.getElementById('sqLinkWrap').innerHTML = `<a href="${sq.last_link}" target="_blank" style="color:var(--gold);">Ver último post en vivo ↗</a>`;
  }

  const bRows = (d.wallet.balances || []).map(b =>
    `<tr><td><b>${b.asset}</b></td><td>${b.free}</td><td>${b.locked}</td><td>$${Number(b.usd_est).toFixed(2)}</td></tr>`
  ).join('');
  document.getElementById('tblBalances').innerHTML = bRows || '<tr><td colspan="4">Sin saldos</td></tr>';

  const sRows = (sh.recent || []).map(s =>
    `<tr><td><b>${s.symbol}</b></td><td>${s.strategy}</td><td>$${Number(s.entry).toFixed(2)}</td><td>${s.status}</td><td>${s.net_pnl_pct !== null ? (s.net_pnl_pct > 0 ? '+' : '') + s.net_pnl_pct + '%' : '—'}</td></tr>`
  ).join('');
  document.getElementById('tblShadow').innerHTML = sRows || '<tr><td colspan="5" style="color:var(--muted);">Esperando primera señal autorizada…</td></tr>';

  const eRows = (d.events || []).slice(0, 14).map(ev =>
    `<tr><td style="color:var(--muted);">${ev.ts.slice(11,19)}</td><td><b>${ev.symbol}</b></td><td>${ev.event}</td><td style="color:var(--muted);">${ev.detail}</td></tr>`
  ).join('');
  document.getElementById('tblEvents').innerHTML = eRows || '<tr><td colspan="4">Sin eventos</td></tr>';

  document.getElementById('logBox').textContent = (d.logs || []).join('\n') || 'Sin logs recientes.';
}

async function loadRadar(force=false) {
  const r = await fetch('/api/fehu/radar' + (force ? '?force=1' : ''));
  const d = await r.json();
  document.getElementById('radarTime').textContent = new Date(d.updated_at).toLocaleTimeString();

  document.getElementById('tblCrypto').innerHTML = (d.crypto || []).map(c => c.error
    ? `<tr><td><b>${c.symbol}</b></td><td colspan="4" style="color:var(--amber);">${c.error}</td></tr>`
    : `<tr><td><b>${c.symbol}</b></td><td>$${c.price}</td><td>${regimeTag(c.regime)}</td><td>${c.rsi14}</td><td>${c.atr_pct}%</td></tr>`
  ).join('');

  document.getElementById('tblEquities').innerHTML = (d.equities || []).map(q => q.error
    ? `<tr><td><b>${q.symbol}</b></td><td colspan="3" style="color:var(--amber);">${q.error}</td></tr>`
    : `<tr><td><b>${q.symbol}</b></td><td>$${q.price}</td><td>${regimeTag(q.regime)}</td><td>${q.rsi14}</td></tr>`
  ).join('');
}

async function loadAlpha(force=false) {
  try {
    const r = await fetch('/api/fehu/alpha' + (force ? '?force=1' : ''));
    const d = await r.json();
    const orc = d.oracles || {};
    const der = orc.deribit || {};
    const mac = orc.macro || {};
    const xbtc = (orc.funding || {}).cross_exchange_btc || {};
    const gate = d.entry_gate || {};

    const gp = document.getElementById('gatePill');
    gp.textContent = gate.allowed ? `AUTORIZADO (${gate.size_multiplier}x)` : `BLOQUEADO`;
    gp.className = 'tag ' + (gate.allowed ? 'bull' : 'bear');

    document.getElementById('tblOracles').innerHTML = [
      `<tr><td><b>Deribit BTC DVOL (30d IV)</b></td><td>${(der.btc_dvol||{}).dvol || 'n/d'} (${(der.btc_dvol||{}).regime || '—'})</td></tr>`,
      `<tr><td><b>Deribit Options Skew (Put-Call)</b></td><td>${(der.btc_skew||{}).put_minus_call_iv_skew ?? '0'} pts · P/C OI: ${(der.btc_skew||{}).put_call_oi_ratio ?? '—'} (${(der.btc_skew||{}).stance || '—'})</td></tr>`,
      `<tr><td><b>Funding BTC Multi-Exchange</b></td><td>Bin: ${xbtc.binance_apy ?? '—'}% · Byb: ${xbtc.bybit_apy ?? '—'}% · HL: ${xbtc.hyperliquid_apy ?? '—'}%</td></tr>`,
      `<tr><td><b>Termómetro Macro Wall Street</b></td><td>VIX: ${mac.vix || '—'} · US10Y: ${mac.us10y_yield_pct || '—'}% · DXY: ${mac.dxy_index || '—'} (${mac.macro_regime || '—'})</td></tr>`
    ].join('');

    const ba = d.binance_alpha || {};
    document.getElementById('tblCarry').innerHTML = (ba.cash_and_carry || []).slice(0, 6).map(c =>
      `<tr><td><b>${c.symbol}</b></td><td>${c.funding_8h_pct}%</td><td><span class="tag ${c.actionable ? 'bull' : 'range'}">${c.effective_1x_capital_apy_pct}% APY</span></td><td>${c.breakeven_days !== null ? c.breakeven_days + ' días' : 'n/a'}</td></tr>`
    ).join('') || '<tr><td colspan="4">Sin datos de perpetuos</td></tr>';

    const sr = ba.stablecoin_rails || {};
    document.getElementById('tblZeroFee').innerHTML = (sr.routes || []).map(rt =>
      `<tr><td><b>${rt.symbol}</b></td><td>${rt.spread_bps}</td><td>${rt.maker_fee_bps} bps</td><td><b>${rt.effective_cost_bps} bps</b></td></tr>`
    ).concat((sr.pegs || []).map(pg =>
      `<tr><td>Paridad ${pg.pair}</td><td>Bid ${pg.bid}</td><td>Ask ${pg.ask}</td><td><span class="tag range">${pg.deviation_bps} bps</span></td></tr>`
    )).join('') || '<tr><td colspan="4">Sin cotización</td></tr>';

    const carryOpen = (ba.open_carry_positions || []).slice(0, 3).map(p =>
      `<tr><td>Cobertura ${p.symbol} (${p.mode})</td><td>$${p.notional_usdt} · ${p.entry_apy_pct}% APY</td></tr>`
    );
    const polyRows = (mac.polymarket_catalysts || []).slice(0, 4).map(p =>
      `<tr><td>${p.title}</td><td><b>${p.yes_prob_pct !== null ? p.yes_prob_pct + '% Sí' : 'Activo'}</b></td></tr>`
    );
    document.getElementById('tblPoly').innerHTML = carryOpen.concat(polyRows).join('') || '<tr><td colspan="2" style="color:var(--muted);">Sin catalizadores activos</td></tr>';

    const ibp = d.ibkr_pro || {};
    document.getElementById('tblWheel').innerHTML = (ibp.wheel_options || []).map(w =>
      `<tr><td><b>${w.symbol}</b></td><td>$${w.spot}</td><td>${w.recommended_leg}</td><td>$${w.csp_strike_18d}</td><td><span class="tag bull">${w.annualized_premium_yield_pct}% Est.</span></td></tr>`
    ).join('') || '<tr><td colspan="5">Sin datos de opciones</td></tr>';

    const alp = d.alpaca_cloud || {};
    const mfs = (ibp.micro_futures || []).map(f =>
      `<tr><td><b>CME ${f.symbol} (${f.contract_month})</b></td><td>${f.description} · Mult $${f.point_multiplier_usd}/pt · Exento PDT (23h/5d)</td></tr>`
    );
    document.getElementById('tblAlpacaFutures').innerHTML = [
      `<tr><td><b>Alpaca Markets Cloud</b></td><td>Modo: <b>${alp.mode || 'STANDBY'}</b> · $0 Comisión · Fraccionales desde $1 USD</td></tr>`,
      `<tr><td><b>IBKR Ejecución &amp; Tesorería</b></td><td>IBAlgo Adaptive + Fraccionales · Reserva T-Bills (${(ibp.treasury_sweep||{}).etf || 'SGOV'} ~4.65% USD)</td></tr>`
    ].concat(mfs).join('');

    const sc = d.scaling || {};
    const dw = sc.darwinex || {};
    const bl = sc.binance_lead_trader || {};
    document.getElementById('tblScaling').innerHTML = [
      `<tr><td><b>Darwinex / DarwinIA (IBKR)</b></td><td>Avance: ${dw.experience_progress_pct || 0}% · VaR 95% Est: ${dw.est_monthly_var_95_pct}% (Mult DARWIN ${dw.darwin_risk_normalization_mult}x)</td></tr>`,
      `<tr><td><b>Hito Darwinex</b></td><td style="color:var(--muted);">${dw.next_milestone || '—'}</td></tr>`,
      `<tr><td><b>Binance Spot Lead Trader</b></td><td>Profit Share: ${bl.profit_sharing_pct || '10%-30%'} · ${bl.next_milestone || '—'}</td></tr>`
    ].join('');

    document.getElementById('tblProjections').innerHTML = (sc.fee_revenue_projections || []).map(p =>
      `<tr><td>${p.tier}</td><td><b style="color:var(--gold);">+$${p.est_monthly_fee_usd}/mes</b></td></tr>`
    ).join('');
  } catch (e) {
    console.warn('loadAlpha aviso:', e);
  }
}

async function runAction(action) {
  showToast('Ejecutando: ' + action + '…');
  try {
    const r = await fetch('/api/fehu/action', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({action})
    });
    const d = await r.json();
    if (d.preview) {
      document.getElementById('sqPreviewBox').value = d.preview + `\n\n[${d.chars || d.preview.length} caracteres]`;
    }
    showToast(d.message || (d.ok ? 'Acción completada.' : 'Aviso en ejecución.'));
    await Promise.all([loadOverview(), loadAlpha(false)]);
  } catch (e) {
    showToast('Error de red al ejecutar acción: ' + e);
  }
}

async function loadCredentials() {
  try {
    const r = await fetch('/api/fehu/credentials');
    if (!r.ok) return;
    const d = await r.json();
    document.getElementById('tblRails').innerHTML = (d.rails || []).map(x =>
      `<tr><td><b>${x.name}</b></td><td><span class="tag ${x.ready ? 'bull' : 'range'}">${x.ready ? 'CONECTADO' : 'PENDIENTE'}</span></td><td style="color:var(--muted);">${x.autonomous_mode}</td></tr>`
    ).join('');
    const f = d.flags || {};
    document.getElementById('chkAlpEnabled').checked = Boolean(f.alpaca_enabled || !f.alpaca_keys_configured);
    document.getElementById('chkAlpPaper').checked = f.alpaca_paper !== false;
    document.getElementById('chkIbkrEnabled').checked = Boolean(f.ibkr_enabled);
    if (f.ibkr_port) document.getElementById('selIbkrPort').value = String(f.ibkr_port);
    document.getElementById('btnSaveCreds').disabled = !d.can_edit_secrets;
  } catch (e) {
    console.warn('loadCredentials aviso:', e);
  }
}

async function saveCredentialsLocal() {
  showToast('Guardando llaves en .env local y verificando…');
  const updates = {
    ALPACA_ENABLED: document.getElementById('chkAlpEnabled').checked ? 'true' : 'false',
    ALPACA_PAPER: document.getElementById('chkAlpPaper').checked ? 'true' : 'false',
    ALPACA_API_KEY: document.getElementById('inpAlpKey').value.trim(),
    ALPACA_API_SECRET: document.getElementById('inpAlpSec').value.trim(),
    IBKR_ENABLED: document.getElementById('chkIbkrEnabled').checked ? 'true' : 'false',
    IBKR_PORT: document.getElementById('selIbkrPort').value,
    IBKR_FLEX_TOKEN: document.getElementById('inpFlexTok').value.trim(),
    IBKR_FLEX_QUERY_ID: document.getElementById('inpFlexQid').value.trim(),
  };
  const r = await fetch('/api/fehu/credentials', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({updates})
  });
  const d = await r.json();
  document.getElementById('inpAlpKey').value = '';
  document.getElementById('inpAlpSec').value = '';
  document.getElementById('inpFlexTok').value = '';
  showToast(d.message || 'Guardado.');
  if (d.verification) {
    document.getElementById('verifyOutput').textContent = 'Resultado prueba en vivo: ' + JSON.stringify(d.verification);
  }
  await Promise.all([loadCredentials(), loadAlpha(true)]);
}

async function verifyConnectionsNow() {
  showToast('Probando conectividad en vivo…');
  const r = await fetch('/api/fehu/credentials', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({verify_only: true})
  });
  const d = await r.json();
  if (d.checks) {
    document.getElementById('verifyOutput').textContent = 'Prueba en vivo: ' + JSON.stringify(d.checks);
  }
  showToast(d.message || 'Conectividad verificada.');
  await loadCredentials();
}

async function refreshAll(force=false) {
  await Promise.all([loadOverview(), loadRadar(force), loadAlpha(force), loadCredentials()]);
}

refreshAll(false);
setInterval(() => loadOverview(), 15000);
setInterval(() => loadRadar(false), 60000);
</script>
</body>
</html>
"""
