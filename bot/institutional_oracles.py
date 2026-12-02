"""Oráculos Institucionales Multi-Mercado (Proyecto Fehu ᚠ).

Integra señales adelantadas de grado institucional (100% públicas, costo $0):
1. Deribit Volatility & Options Skew Oracle:
   - Índice DVOL (Volatilidad Implícita a 30 días en BTC/ETH, el "VIX Cripto").
   - Put/Call Open Interest Ratio y sesgo de volatilidad implícita (Put IV - Call IV).
2. Multi-Venue Funding & Basis Oracle (Binance USDⓈ-M + Bybit + Hyperliquid):
   - Tasa de fondeo cada 8h, APY anualizado para Cash-and-Carry y prima Spot/Perp.
   - Detección de sobreapalancamiento alcista (riesgo de cascada de liquidaciones)
     y fondeo negativo (combustible para short-squeeze).
3. Macro & Prediction Market Oracle (Polymarket Gamma + VIX / DXY / US10Y):
   - Probabilidades implícitas con dinero real sobre eventos Fed/Macro y termómetro
     de liquidez global (VIX, DXY, rendimiento del Tesoro a 10 años).

Todas las consultas tienen timeout estricto, caché con TTL y degradación elegante
(fail-open controlado) para nunca interrumpir el bucle operativo ante caídas externas.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any

import requests

from bot.yfinance_engine import YFinanceDataEngine

log = logging.getLogger("oracles")

_ORACLE_LOCK = threading.Lock()
_ORACLE_CACHE: dict[str, tuple[float, Any]] = {}


def _sf(val: Any, default: float = 0.0) -> float:
    try:
        if val is None:
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def _cached_get(key: str, ttl_seconds: float, builder) -> Any:
    now = time.time()
    with _ORACLE_LOCK:
        entry = _ORACLE_CACHE.get(key)
        if entry is not None and (now - entry[0]) < ttl_seconds:
            return entry[1]
    val = builder()
    with _ORACLE_LOCK:
        _ORACLE_CACHE[key] = (time.time(), val)
    return val


def clear_oracle_cache() -> None:
    with _ORACLE_LOCK:
        _ORACLE_CACHE.clear()


class DeribitVolatilityOracle:
    """Consulta DVOL y estructura de opciones en Deribit sin requerir API Key."""

    BASE_URL = "https://www.deribit.com/api/v2/public"

    @classmethod
    def fetch_dvol(cls, currency: str = "BTC", timeout: float = 4.0) -> dict[str, Any]:
        now_ms = int(time.time() * 1000)
        start_ms = now_ms - (24 * 3600 * 1000)
        url = f"{cls.BASE_URL}/get_volatility_index_data"
        params = {
            "currency": currency.upper(),
            "start_timestamp": start_ms,
            "end_timestamp": now_ms,
            "resolution": "3600",
        }
        try:
            resp = requests.get(url, params=params, timeout=timeout)
            resp.raise_for_status()
            payload = resp.json()
            rows = (payload.get("result") or {}).get("data") or []
            if rows:
                last = rows[-1]
                first = rows[0]
                # Formato Deribit: [timestamp, open, high, low, close]
                dvol_close = _sf(last[4])
                dvol_open_24h = _sf(first[1], dvol_close)
                change_24h = dvol_close - dvol_open_24h
                regime = "NORMAL"
                if dvol_close >= 75.0:
                    regime = "PANIC_VOLATILITY"
                elif dvol_close >= 60.0:
                    regime = "ELEVATED_STRESS"
                elif dvol_close <= 42.0:
                    regime = "LOW_VOL_COMPRESSION"
                return {
                    "ok": True,
                    "currency": currency.upper(),
                    "dvol": round(dvol_close, 2),
                    "change_24h": round(change_24h, 2),
                    "regime": regime,
                }
        except Exception as exc:
            log.debug("Deribit DVOL (%s) no disponible: %s", currency, exc)
        return {
            "ok": False,
            "currency": currency.upper(),
            "dvol": 0.0,
            "change_24h": 0.0,
            "regime": "UNAVAILABLE",
        }

    @classmethod
    def fetch_options_skew(cls, currency: str = "BTC", timeout: float = 4.5) -> dict[str, Any]:
        url = f"{cls.BASE_URL}/get_book_summary_by_currency"
        params = {"currency": currency.upper(), "kind": "option"}
        try:
            resp = requests.get(url, params=params, timeout=timeout)
            resp.raise_for_status()
            rows = resp.json().get("result") or []
            put_oi = 0.0
            call_oi = 0.0
            put_iv_weighted = 0.0
            call_iv_weighted = 0.0

            for item in rows:
                inst = str(item.get("instrument_name") or "")
                oi = _sf(item.get("open_interest"))
                mark_iv = _sf(item.get("mark_iv"))
                if oi <= 0 or mark_iv <= 0 or mark_iv > 250:
                    continue
                if inst.endswith("-P"):
                    put_oi += oi
                    put_iv_weighted += mark_iv * oi
                elif inst.endswith("-C"):
                    call_oi += oi
                    call_iv_weighted += mark_iv * oi

            pc_ratio = (put_oi / call_oi) if call_oi > 0 else 1.0
            avg_put_iv = (put_iv_weighted / put_oi) if put_oi > 0 else 0.0
            avg_call_iv = (call_iv_weighted / call_oi) if call_oi > 0 else 0.0
            iv_skew = avg_put_iv - avg_call_iv  # > 0 significa prima defensiva en Puts

            stance = "NEUTRAL_BALANCED"
            if iv_skew >= 6.0 or pc_ratio >= 1.15:
                stance = "BEARISH_HEDGING"
            elif iv_skew <= -4.0 and pc_ratio <= 0.65:
                stance = "CALL_EUPHORIA"

            return {
                "ok": True,
                "currency": currency.upper(),
                "put_call_oi_ratio": round(pc_ratio, 3),
                "avg_put_iv": round(avg_put_iv, 2),
                "avg_call_iv": round(avg_call_iv, 2),
                "put_minus_call_iv_skew": round(iv_skew, 2),
                "stance": stance,
                "total_contracts_oi": round(put_oi + call_oi, 1),
            }
        except Exception as exc:
            log.debug("Deribit Options Skew (%s) no disponible: %s", currency, exc)
            return {
                "ok": False,
                "currency": currency.upper(),
                "put_call_oi_ratio": 0.0,
                "put_minus_call_iv_skew": 0.0,
                "stance": "UNAVAILABLE",
            }


class MultiVenueFundingOracle:
    """Escáner multi-exchange de Funding Rates y prima Spot-Perpetuo (Binance, Bybit, Hyperliquid)."""

    BINANCE_FAPI = "https://fapi.binance.com/fapi/v1/premiumIndex"
    BYBIT_TICKERS = "https://api.bybit.com/v5/market/tickers"
    HYPERLIQUID_INFO = "https://api.hyperliquid.xyz/info"

    @classmethod
    def fetch_binance_funding(cls, symbols: list[str] | None = None, timeout: float = 4.0) -> list[dict[str, Any]]:
        targets = {
            s.upper()
            for s in (symbols or ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "LINKUSDT", "AVAXUSDT", "SUIUSDT"])
        }
        try:
            resp = requests.get(cls.BINANCE_FAPI, timeout=timeout)
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, list):
                return []
            out: list[dict[str, Any]] = []
            for row in data:
                sym = str(row.get("symbol") or "").upper()
                if sym not in targets:
                    continue
                mark = _sf(row.get("markPrice"))
                index_p = _sf(row.get("indexPrice"))
                fr_8h = _sf(row.get("lastFundingRate"))
                apy_pct = fr_8h * 3.0 * 365.0 * 100.0
                basis_pct = ((mark - index_p) / index_p * 100.0) if index_p > 0 else 0.0
                state = "NEUTRAL"
                if apy_pct >= 45.0:
                    state = "EXTREME_LONG_CROWDING"
                elif apy_pct >= 12.0:
                    state = "ATTRACTIVE_CARRY_YIELD"
                elif apy_pct <= -5.0:
                    state = "SHORT_SQUEEZE_FUEL"
                out.append(
                    {
                        "symbol": sym,
                        "venue": "Binance USD-M",
                        "mark_price": round(mark, 4 if mark < 10 else 2),
                        "index_price": round(index_p, 4 if index_p < 10 else 2),
                        "basis_pct": round(basis_pct, 4),
                        "funding_8h_pct": round(fr_8h * 100.0, 4),
                        "annualized_apy_pct": round(apy_pct, 2),
                        "state": state,
                    }
                )
            out.sort(key=lambda r: r["annualized_apy_pct"], reverse=True)
            return out
        except Exception as exc:
            log.debug("Binance premiumIndex no disponible: %s", exc)
            return []

    @classmethod
    def fetch_cross_exchange_btc_funding(cls, timeout: float = 3.5) -> dict[str, Any]:
        """Compara tasa anualizada de BTC entre Binance, Bybit y Hyperliquid."""
        venues: dict[str, float | None] = {"binance_apy": None, "bybit_apy": None, "hyperliquid_apy": None}

        # 1. Binance
        b_rows = cls.fetch_binance_funding(["BTCUSDT"], timeout=timeout)
        if b_rows:
            venues["binance_apy"] = b_rows[0]["annualized_apy_pct"]

        # 2. Bybit V5 Linear
        try:
            r_byb = requests.get(
                cls.BYBIT_TICKERS,
                params={"category": "linear", "symbol": "BTCUSDT"},
                timeout=timeout,
            )
            r_byb.raise_for_status()
            lst = ((r_byb.json().get("result") or {}).get("list")) or []
            if lst:
                fr = _sf(lst[0].get("fundingRate"))
                venues["bybit_apy"] = round(fr * 3.0 * 365.0 * 100.0, 2)
        except Exception as exc:
            log.debug("Bybit funding no disponible: %s", exc)

        # 3. Hyperliquid On-Chain Perps (tasa por 1h -> *24*365)
        try:
            r_hl = requests.post(
                cls.HYPERLIQUID_INFO,
                json={"type": "metaAndAssetCtxs"},
                timeout=timeout,
            )
            r_hl.raise_for_status()
            hl_data = r_hl.json()
            if isinstance(hl_data, list) and len(hl_data) >= 2:
                universe = (hl_data[0] or {}).get("universe") or []
                ctxs = hl_data[1] or []
                for idx, meta in enumerate(universe):
                    if str(meta.get("name") or "").upper() == "BTC" and idx < len(ctxs):
                        hr_1h = _sf(ctxs[idx].get("funding"))
                        venues["hyperliquid_apy"] = round(hr_1h * 24.0 * 365.0 * 100.0, 2)
                        break
        except Exception as exc:
            log.debug("Hyperliquid funding no disponible: %s", exc)

        valid = [v for v in venues.values() if v is not None]
        spread = (max(valid) - min(valid)) if len(valid) >= 2 else 0.0
        return {
            **venues,
            "max_venue_spread_apy_pct": round(spread, 2),
            "arbitrage_opportunity": spread >= 8.0,
        }


class MacroPredictionOracle:
    """Termómetro Macro Institucional (VIX, DXY, US10Y + Polymarket Event Probabilities)."""

    POLYMARKET_EVENTS = "https://gamma-api.polymarket.com/events"

    @classmethod
    def fetch_macro_indicators(cls) -> dict[str, Any]:
        yf = YFinanceDataEngine(ttl_seconds=180.0)
        metrics: dict[str, float] = {}
        mapping = {"vix": "^VIX", "us10y": "^TNX", "dxy": "DX-Y.NYB"}
        for key, ticker in mapping.items():
            try:
                df = yf.get_klines(ticker, interval="1d", limit=5)
                if df is not None and not df.empty:
                    metrics[key] = round(float(df["close"].iloc[-1]), 2)
            except Exception:
                pass

        vix = metrics.get("vix", 0.0)
        regime = "NEUTRAL"
        if vix >= 32.0:
            regime = "SYSTEMIC_STRESS"
        elif vix >= 24.0:
            regime = "RISK_OFF_CAUTION"
        elif 0 < vix <= 17.5:
            regime = "RISK_ON_SUPPORTIVE"

        return {
            "vix": vix,
            "us10y_yield_pct": metrics.get("us10y", 0.0),
            "dxy_index": metrics.get("dxy", 0.0),
            "macro_regime": regime,
        }

    @classmethod
    def fetch_polymarket_macro(cls, timeout: float = 4.0) -> list[dict[str, Any]]:
        try:
            resp = requests.get(
                cls.POLYMARKET_EVENTS,
                params={"closed": "false", "active": "true", "limit": "25"},
                timeout=timeout,
            )
            resp.raise_for_status()
            events = resp.json()
            if not isinstance(events, list):
                return []

            keywords = ("fed", "rate", "recession", "inflation", "cpi", "tariff", "bitcoin", "treasury", "fomc")
            highlights: list[dict[str, Any]] = []
            for ev in events:
                title = str(ev.get("title") or "")
                if not any(k in title.lower() for k in keywords):
                    continue
                markets = ev.get("markets") or []
                prob_pct = None
                if markets and isinstance(markets[0], dict):
                    raw_prices = markets[0].get("outcomePrices")
                    if isinstance(raw_prices, str):
                        try:
                            import json as _json
                            parsed_p = _json.loads(raw_prices)
                            if parsed_p:
                                prob_pct = round(_sf(parsed_p[0]) * 100.0, 1)
                        except Exception:
                            pass
                    elif isinstance(raw_prices, list) and raw_prices:
                        prob_pct = round(_sf(raw_prices[0]) * 100.0, 1)
                highlights.append(
                    {
                        "title": title[:110],
                        "yes_prob_pct": prob_pct,
                        "volume_usd": round(_sf(ev.get("volume")), 0),
                    }
                )
                if len(highlights) >= 5:
                    break
            return highlights
        except Exception as exc:
            log.debug("Polymarket Gamma no disponible: %s", exc)
            return []


class InstitutionalOracleHub:
    """Fachada unificada con caché TTL y compuerta cuantitativa de entrada/tamaño."""

    def __init__(self, ttl_seconds: float = 180.0) -> None:
        self.ttl_seconds = ttl_seconds

    def snapshot(self, symbols: list[str] | None = None, force: bool = False) -> dict[str, Any]:
        if force:
            clear_oracle_cache()

        def _build() -> dict[str, Any]:
            btc_dvol = DeribitVolatilityOracle.fetch_dvol("BTC")
            eth_dvol = DeribitVolatilityOracle.fetch_dvol("ETH")
            btc_skew = DeribitVolatilityOracle.fetch_options_skew("BTC")
            funding_rows = MultiVenueFundingOracle.fetch_binance_funding(symbols)
            cross_btc = MultiVenueFundingOracle.fetch_cross_exchange_btc_funding()
            macro = MacroPredictionOracle.fetch_macro_indicators()
            poly = MacroPredictionOracle.fetch_polymarket_macro()
            return {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "deribit": {
                    "btc_dvol": btc_dvol,
                    "eth_dvol": eth_dvol,
                    "btc_skew": btc_skew,
                },
                "funding": {
                    "binance_usdm": funding_rows,
                    "cross_exchange_btc": cross_btc,
                },
                "macro": {
                    **macro,
                    "polymarket_catalysts": poly,
                },
            }

        return _cached_get("institutional_snapshot", self.ttl_seconds, _build)

    def evaluate_entry_gate(self, symbol: str, snap: dict[str, Any] | None = None) -> tuple[bool, float, str]:
        """Evalúa si los derivados institucionales y el entorno macro autorizan abrir largos Spot.

        Retorna `(allowed, position_scale_multiplier, reason)`.
        """
        data = snap if snap is not None else self.snapshot()
        dvol = _sf(((data.get("deribit") or {}).get("btc_dvol") or {}).get("dvol"))
        skew = _sf(((data.get("deribit") or {}).get("btc_skew") or {}).get("put_minus_call_iv_skew"))
        vix = _sf((data.get("macro") or {}).get("vix"))

        if dvol >= 82.0:
            return False, 0.0, f"oracle_deribit_dvol_panic:{dvol:.1f}"
        if vix >= 36.0:
            return False, 0.0, f"oracle_macro_vix_shock:{vix:.1f}"

        sym_u = symbol.upper()
        sym_apy = 0.0
        for row in (data.get("funding") or {}).get("binance_usdm") or []:
            if str(row.get("symbol") or "").upper() == sym_u:
                sym_apy = _sf(row.get("annualized_apy_pct"))
                break

        if sym_apy >= 65.0:
            return False, 0.0, f"oracle_extreme_long_crowding:{sym_apy:.1f}%_apy"

        scale = 1.0
        reasons: list[str] = []
        us10y = _sf((data.get("macro") or {}).get("us10y_yield_pct"))
        if skew >= 6.5 or sym_apy >= 35.0 or vix >= 26.0:
            scale = 0.75
            reasons.append("defensive_trim_skew_or_funding")
        elif us10y >= 5.00:
            # Rendimiento del Tesoro 10Y >= 5.0% presiona activos de riesgo (Fed hawkish)
            scale = 0.85
            reasons.append(f"hawkish_us10y_trim:{us10y:.2f}%")
        elif sym_apy <= -5.0 and (0 < dvol <= 62.0):
            scale = 1.10
            reasons.append("short_squeeze_negative_funding_boost")

        return True, scale, (",".join(reasons) if reasons else "ok")
