from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from bot.config import BotConfig
from bot.network import (
    FiduciaryRetryPolicy,
    LRUCache,
    MaxRetriesExceededError,
    MirrorManager,
)

logger = logging.getLogger(__name__)


class BinanceDataClient:
    BASE_URL = "https://api.binance.com"
    BASE_URLS = [
        "https://api.binance.com",
        "https://api1.binance.com",
        "https://api2.binance.com",
        "https://api3.binance.com",
        "https://data-api.binance.vision",
    ]

    def __init__(
        self,
        use_testnet: bool = False,
        mirror_manager: MirrorManager | None = None,
        retry_policy: FiduciaryRetryPolicy | None = None,
    ) -> None:
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.proxies.clear()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            "Accept": "application/json",
        })
        retry = Retry(
            total=2,
            connect=2,
            read=2,
            backoff_factor=0.5,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=("GET",),
        )
        adapter = HTTPAdapter(max_retries=retry)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)

        self.mirror_manager = mirror_manager or MirrorManager(mirrors=self.BASE_URLS, testnet=use_testnet)
        self.retry_policy = retry_policy or FiduciaryRetryPolicy()
        self._cache: LRUCache[tuple[str, str, int], pd.DataFrame] = LRUCache(maxsize=200)

    def get_klines(self, symbol: str, interval: str, limit: int = 500) -> pd.DataFrame:
        cache_key = (symbol.upper(), interval, limit)
        try:
            if limit <= 1000:
                df = self._get_klines_page(symbol, interval, limit)
            else:
                remaining = limit
                end_time = None
                pages = []
                while remaining > 0:
                    page_limit = min(remaining, 1000)
                    page = self._get_klines_page(
                        symbol, interval, page_limit, end_time=end_time
                    )
                    if page.empty:
                        break
                    pages.append(page)
                    first_open_ms = int(page["open_time"].iloc[0].timestamp() * 1000)
                    end_time = first_open_ms - 1
                    remaining -= len(page)
                    if len(page) < page_limit:
                        break

                if not pages:
                    raise RuntimeError("No kline data returned by Binance.")

                df = pd.concat(pages, ignore_index=True)
                df = df.drop_duplicates(subset=["open_time"]).sort_values("open_time")
                df = df.tail(limit).reset_index(drop=True)
        except (requests.exceptions.RequestException, RuntimeError, Exception) as exc:
            cached = self._cache.get(cache_key)
            if cached is not None and not cached.empty:
                logger.warning(
                    f"Fallo de red al obtener klines para {symbol}: {exc}. "
                    f"Sirviendo {len(cached)} velas desde caché LRU de respaldo."
                )
                return cached.copy()
            raise

        self._cache[cache_key] = df.copy()
        return df

    def _get_klines_page(
        self,
        symbol: str,
        interval: str,
        limit: int,
        end_time: int | None = None,
    ) -> pd.DataFrame:
        params: dict[str, Any] = {"symbol": symbol.upper(), "interval": interval, "limit": limit}
        if end_time is not None:
            params["endTime"] = end_time

        candidate_mirrors = self.mirror_manager.get_candidate_mirrors()
        response = None
        last_err: Exception | None = None

        for base in candidate_mirrors:
            url = f"{base}/api/v3/klines"
            try:
                def _do_get():
                    return self.session.get(url, params=params, timeout=(3.5, 12.0))

                resp = self.retry_policy.execute(_do_get)
                if hasattr(resp, "status_code") and resp.status_code == 200:
                    response = resp
                    self.mirror_manager.record_success(base)
                    break
                elif hasattr(resp, "status_code"):
                    last_err = RuntimeError(f"HTTP {resp.status_code} on {base}")
                    self.mirror_manager.mark_degraded(base)
            except Exception as e:
                last_err = e
                self.mirror_manager.mark_degraded(base)
                if self.retry_policy.is_transport_reset(e):
                    try:
                        self.session = requests.Session()
                        self.session.trust_env = False
                        self.session.proxies.clear()
                        self.session.headers.update({
                            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
                            "Accept": "application/json",
                        })
                    except Exception:
                        pass
                continue

        if response is None or response.status_code != 200:
            if last_err is not None:
                logger.warning(f"Fallback klines falló en todos los endpoints para {symbol}: {last_err}")
            raise RuntimeError(f"No kline data returned by Binance for {symbol}.")

        raw = response.json()
        if not raw:
            raise RuntimeError("No kline data returned by Binance.")

        cols = [
            "open_time",
            "open",
            "high",
            "low",
            "close",
            "volume",
            "close_time",
            "quote_asset_volume",
            "number_of_trades",
            "taker_buy_base",
            "taker_buy_quote",
            "ignore",
        ]
        df = pd.DataFrame(raw, columns=cols)
        numeric_cols = ["open", "high", "low", "close", "volume"]
        for c in numeric_cols:
            df[c] = pd.to_numeric(df[c], errors="coerce")

        df["open_time"] = pd.to_datetime(df["open_time"], unit="ms", utc=True)
        df["close_time"] = pd.to_datetime(df["close_time"], unit="ms", utc=True)
        df = df.dropna(subset=numeric_cols).reset_index(drop=True)
        return df[["open_time", "open", "high", "low", "close", "volume", "close_time"]]


@dataclass(frozen=True)
class SymbolFilters:
    min_qty: float = 0.0
    max_qty: float = 0.0
    step_size: float = 0.0
    min_notional: float = 0.0
    min_price: float = 0.0
    max_price: float = 0.0
    tick_size: float = 0.0


@dataclass
class BinanceExecutionClient:
    cfg: BotConfig
    QUOTE_ASSET_SUFFIXES = (
        "USDT",
        "USDC",
        "FDUSD",
        "TUSD",
        "BUSD",
        "BTC",
        "ETH",
        "BNB",
        "EUR",
        "TRY",
        "BRL",
    )
    mirror_manager: MirrorManager = field(init=False)
    retry_policy: FiduciaryRetryPolicy = field(init=False)

    def __post_init__(self) -> None:
        try:
            from binance.client import Client
        except ImportError as exc:
            raise RuntimeError(
                "python-binance is required for live trading. Install requirements first."
            ) from exc

        self.client = Client(
            self.cfg.binance_api_key,
            self.cfg.binance_api_secret,
            testnet=self.cfg.use_testnet,
            requests_params={'timeout': 20}
        )
        self.client.REQUEST_RECVWINDOW = 60000
        self.mirror_manager = MirrorManager(testnet=self.cfg.use_testnet)
        self.retry_policy = FiduciaryRetryPolicy()
        self._apply_mirror(self.mirror_manager.get_active_mirror())
        self.sync_clock()

    def _apply_mirror(self, mirror: str) -> None:
        """Applies active mirror endpoint to underlying binance client."""
        base = mirror.rstrip("/")
        api_url = f"{base}/api"
        if getattr(self.cfg, "use_testnet", False):
            self.client.API_TESTNET_URL = api_url
        else:
            self.client.API_URL = api_url

    def sync_clock(self) -> None:
        import time
        for attempt in range(2):
            try:
                res = self.client.get_server_time()
                server_time = res['serverTime']
                local_time = int(time.time() * 1000)
                self.client.timestamp_offset = server_time - local_time
                logger.info(f"Reloj sincronizado con Binance. Offset: {self.client.timestamp_offset}ms.")
                return
            except Exception as e:
                if attempt == 0 and self.retry_policy.is_transport_reset(e):
                    try:
                        self.client.session = self.client._init_session()
                        continue
                    except Exception:
                        pass
                logger.warning(f"No se pudo sincronizar el offset del reloj con Binance: {e}")

    def _call_signed(self, fn, *args, **kwargs) -> Any:
        """
        Executes a signed API call wrapped with FiduciaryRetryPolicy, mirror failover,
        and clock synchronization on -1021 recvWindow.
        """
        import time
        last_exc: Exception | None = None
        max_attempts = self.retry_policy.max_retries

        for attempt in range(max_attempts + 1):
            try:
                res = fn(*args, **kwargs)
                if hasattr(res, "status_code") and res.status_code in self.retry_policy.retry_statuses:
                    if attempt >= max_attempts:
                        return res
                    retry_after = self.retry_policy._extract_retry_after(res)
                    delay = self.retry_policy.calculate_delay(attempt, retry_after)
                    if res.status_code in (500, 502, 503, 504):
                        active = self.mirror_manager.get_active_mirror()
                        self.mirror_manager.mark_degraded(active)
                        self._apply_mirror(self.mirror_manager.get_active_mirror())
                    time.sleep(delay)
                    continue

                active = self.mirror_manager.get_active_mirror()
                self.mirror_manager.record_success(active)
                return res

            except Exception as e:
                last_exc = e
                err_msg = str(e)
                if "-1021" in err_msg or "recvWindow" in err_msg:
                    logger.warning("Desfase de reloj detectado (-1021 / recvWindow). Re-sincronizando con Binance y reintentando...")
                    self.sync_clock()
                    time.sleep(0.2)
                    if attempt < max_attempts:
                        continue

                # Protección contra baneo de IP HTTP 418 y exceso de peso -1003 (Too Many Requests)
                if "418" in err_msg or "ip banned" in err_msg.lower():
                    logger.error("HTTP 418 detectado (IP temporalmente bloqueada por Binance). Abortando reintentos rápidos para no extender sanción.")
                    raise

                if "-1003" in err_msg or "too many requests" in err_msg.lower():
                    if attempt >= max_attempts:
                        raise
                    cooloff = max(self.retry_policy.calculate_delay(attempt, None), 5.0 * (attempt + 1))
                    logger.warning("Límite de peso Binance (-1003) detectado. Enfriando %.1fs antes de reintentar...", cooloff)
                    time.sleep(cooloff)
                    continue

                if not self.retry_policy.is_retryable_exception(e):
                    raise

                if attempt >= max_attempts:
                    raise

                active = self.mirror_manager.get_active_mirror()
                self.mirror_manager.mark_degraded(active)
                new_mirror = self.mirror_manager.get_active_mirror()
                if new_mirror != active:
                    logger.warning(f"Mirror failover: {active} -> {new_mirror}")
                    self._apply_mirror(new_mirror)

                if self.retry_policy.is_transport_reset(e):
                    try:
                        self.client.session = self.client._init_session()
                    except Exception:
                        pass

                retry_after = self.retry_policy._extract_retry_after_from_exc(e)
                delay = self.retry_policy.calculate_delay(attempt, retry_after)
                logger.warning(
                    f"Signed API call failed with {type(e).__name__}: {e}. "
                    f"Retrying (attempt {attempt + 1}/{max_attempts}) in {delay:.2f}s..."
                )
                time.sleep(delay)

        if last_exc is not None:
            raise last_exc

    @staticmethod
    def format_plain_decimal(value: float | str | Decimal) -> str:
        """Formatea un número decimal sin notación científica ('9e-05' -> '0.00009') ni basura IEEE-754."""
        d = Decimal(str(value))
        s = f"{d:f}"
        if "." in s:
            s = s.rstrip("0").rstrip(".")
        return s or "0"

    def create_market_buy(
        self,
        symbol: str,
        quantity: float,
        newClientOrderId: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        client_id = newClientOrderId or kwargs.get("new_client_order_id")
        params: dict[str, Any] = {
            "symbol": symbol.upper(),
            "side": "BUY",
            "type": "MARKET",
            "quantity": self.format_plain_decimal(quantity),
        }
        if client_id:
            params["newClientOrderId"] = client_id
        return self._call_signed(self.client.create_order, **params)

    def create_market_sell(
        self,
        symbol: str,
        quantity: float,
        newClientOrderId: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        client_id = newClientOrderId or kwargs.get("new_client_order_id")
        params: dict[str, Any] = {
            "symbol": symbol.upper(),
            "side": "SELL",
            "type": "MARKET",
            "quantity": self.format_plain_decimal(quantity),
        }
        if client_id:
            params["newClientOrderId"] = client_id
        return self._call_signed(self.client.create_order, **params)

    def create_limit_maker_buy(
        self,
        symbol: str,
        quantity: float,
        price: str | float,
        newClientOrderId: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "symbol": symbol.upper(),
            "side": "BUY",
            "type": "LIMIT_MAKER",
            "quantity": quantity,
            "price": str(price),
        }
        if newClientOrderId:
            params["newClientOrderId"] = newClientOrderId
        return self._call_signed(self.client.create_order, **params)

    def create_limit_maker_sell(
        self,
        symbol: str,
        quantity: float,
        price: str | float,
        newClientOrderId: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "symbol": symbol.upper(),
            "side": "SELL",
            "type": "LIMIT_MAKER",
            "quantity": quantity,
            "price": str(price),
        }
        if newClientOrderId:
            params["newClientOrderId"] = newClientOrderId
        return self._call_signed(self.client.create_order, **params)

    def execute_smart_maker_buy(
        self,
        symbol: str,
        quantity: float,
        bid_price: float,
        filters: SymbolFilters,
        timeout_seconds: int = 10,
        newClientOrderId: str | None = None,
    ) -> dict[str, Any]:
        """Intenta compra LIMIT_MAKER (Post-Only) en el best bid para ahorrar comisiones.

        Si la orden cruzaría el libro (-2010) o no se llena dentro de `timeout_seconds`,
        cancela el remanente y cae de forma segura a orden MARKET por la cantidad faltante.
        """
        price_str = self.format_price(bid_price, filters)
        qty_norm = self.normalize_quantity(quantity, filters)
        if qty_norm <= 0 or float(price_str) <= 0:
            return self.create_market_buy(symbol, quantity, newClientOrderId=newClientOrderId)

        try:
            maker_order = self.create_limit_maker_buy(
                symbol=symbol,
                quantity=qty_norm,
                price=price_str,
                newClientOrderId=newClientOrderId,
            )
        except Exception as exc:
            msg = str(exc)
            if "-2010" in msg or "immediately match" in msg.lower():
                logger.info("[%s] LIMIT_MAKER cruzaría spread; fallback a MARKET.", symbol)
                return self.create_market_buy(symbol, qty_norm, newClientOrderId=newClientOrderId)
            raise

        order_id = maker_order.get("orderId") if isinstance(maker_order, dict) else None
        status = str(maker_order.get("status", "")).upper() if isinstance(maker_order, dict) else ""
        if status == "FILLED" or order_id is None:
            return maker_order

        deadline = time.time() + max(1, int(timeout_seconds))
        latest = maker_order
        while time.time() < deadline:
            time.sleep(1.0)
            try:
                latest = self.get_order_status(symbol, int(order_id))
                st = str(latest.get("status", "")).upper()
                if st in {"FILLED", "CANCELED", "REJECTED", "EXPIRED"}:
                    if st == "FILLED":
                        return latest
                    break
            except Exception:
                pass

        # Cancelar remanente no ejecutado y completar por MARKET si alcanza min_notional
        try:
            latest = self.cancel_order(symbol, int(order_id))
        except Exception:
            try:
                latest = self.get_order_status(symbol, int(order_id))
            except Exception:
                pass

        executed_qty = self._to_float(latest.get("executedQty"), 0.0) if isinstance(latest, dict) else 0.0
        remaining_qty = self.normalize_quantity(max(qty_norm - executed_qty, 0.0), filters)
        if remaining_qty > 0 and self.notional_is_valid(remaining_qty, float(price_str), filters):
            fallback_cid = f"{newClientOrderId}_MKT" if newClientOrderId else None
            mkt_order = self.create_market_buy(symbol, remaining_qty, newClientOrderId=fallback_cid)
            if executed_qty > 0 and isinstance(mkt_order, dict):
                mkt_exec = self._to_float(mkt_order.get("executedQty"), remaining_qty)
                mkt_order["executedQty"] = str(executed_qty + mkt_exec)
                mkt_quote = self._to_float(mkt_order.get("cummulativeQuoteQty"), 0.0)
                maker_quote = self._to_float(latest.get("cummulativeQuoteQty"), 0.0)
                mkt_order["cummulativeQuoteQty"] = str(maker_quote + mkt_quote)
            return mkt_order
        return latest

    def normalize_price(self, price: float, filters: SymbolFilters) -> float:
        p = max(price, 0.0)
        if filters.min_price > 0:
            p = max(p, filters.min_price)
        if filters.max_price > 0:
            p = min(p, filters.max_price)
        if filters.tick_size > 0:
            p = self.floor_to_step(p, filters.tick_size)
        return max(p, 0.0)

    def format_price(self, price: float, filters: SymbolFilters) -> str:
        normalized = self.normalize_price(price, filters)
        tick_str = self.format_plain_decimal(filters.tick_size)
        decimals = len(tick_str.split(".")[1]) if "." in tick_str else 0
        return f"{normalized:.{decimals}f}"

    def format_quantity(self, quantity: float, filters: SymbolFilters) -> str:
        normalized = self.normalize_quantity(quantity, filters)
        step_str = self.format_plain_decimal(filters.step_size)
        decimals = len(step_str.split(".")[1]) if "." in step_str else 0
        return f"{normalized:.{decimals}f}"

    def create_stop_loss_limit(
        self,
        symbol: str,
        quantity: float,
        stop_price: float,
        limit_price: float,
        filters: SymbolFilters,
        newClientOrderId: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        client_id = newClientOrderId or kwargs.get("new_client_order_id")
        qty_str = self.format_quantity(quantity, filters)
        stop_str = self.format_price(stop_price, filters)
        limit_str = self.format_price(limit_price, filters)
        params: dict[str, Any] = {
            "symbol": symbol.upper(),
            "side": "SELL",
            "type": "STOP_LOSS_LIMIT",
            "timeInForce": "GTC",
            "quantity": qty_str,
            "price": limit_str,
            "stopPrice": stop_str,
        }
        if client_id:
            params["newClientOrderId"] = client_id
        return self._call_signed(self.client.create_order, **params)

    def create_take_profit_limit(
        self,
        symbol: str,
        quantity: float,
        stop_price: float,
        limit_price: float,
        filters: SymbolFilters,
        newClientOrderId: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        client_id = newClientOrderId or kwargs.get("new_client_order_id")
        qty_str = self.format_quantity(quantity, filters)
        stop_str = self.format_price(stop_price, filters)
        limit_str = self.format_price(limit_price, filters)
        params: dict[str, Any] = {
            "symbol": symbol.upper(),
            "side": "SELL",
            "type": "TAKE_PROFIT_LIMIT",
            "timeInForce": "GTC",
            "quantity": qty_str,
            "price": limit_str,
            "stopPrice": stop_str,
        }
        if client_id:
            params["newClientOrderId"] = client_id
        return self._call_signed(self.client.create_order, **params)

    def create_oco_sell(
        self,
        symbol: str,
        quantity: float,
        take_profit_price: float,
        stop_price: float,
        stop_limit_price: float,
        filters: SymbolFilters,
        listClientOrderId: str | None = None,
    ) -> dict[str, Any]:
        """Coloca orden OCO nativa en Spot (Take Profit LIMIT_MAKER + Stop Loss STOP_LOSS_LIMIT) sin doble bloqueo de saldo."""
        qty_str = self.format_quantity(quantity, filters)
        tp_str = self.format_price(take_profit_price, filters)
        stop_str = self.format_price(stop_price, filters)
        stop_limit_str = self.format_price(stop_limit_price, filters)
        params: dict[str, Any] = {
            "symbol": symbol.upper(),
            "side": "SELL",
            "quantity": qty_str,
            "price": tp_str,
            "stopPrice": stop_str,
            "stopLimitPrice": stop_limit_str,
            "stopLimitTimeInForce": "GTC",
        }
        if listClientOrderId:
            params["listClientOrderId"] = listClientOrderId
        res = self._call_signed(self.client.create_oco_order, **params)
        sl_id = None
        tp_id = None
        if isinstance(res, dict):
            for rep in res.get("orderReports", []) or []:
                otype = str(rep.get("type", "")).upper()
                if "STOP_LOSS" in otype:
                    sl_id = str(rep.get("orderId", "")) or None
                elif otype in {"LIMIT_MAKER", "LIMIT", "TAKE_PROFIT_LIMIT"}:
                    tp_id = str(rep.get("orderId", "")) or None
            res["sl_order_id"] = sl_id
            res["tp_order_id"] = tp_id
        return res

    @staticmethod
    def compute_net_filled_qty(order: dict[str, Any], base_asset: str, default_qty: float) -> float:
        """Resta comisiones cobradas en el activo base (cuando no hay BNB suficiente) para evitar error -2010 al vender."""
        if not isinstance(order, dict):
            return max(float(default_qty), 0.0)
        raw_exec = BinanceExecutionClient._to_float(order.get("executedQty"), default_qty)
        if raw_exec <= 0:
            raw_exec = float(default_qty)
        base_comm = 0.0
        target_asset = (base_asset or "").upper()
        for fill in order.get("fills", []) or []:
            if isinstance(fill, dict) and str(fill.get("commissionAsset", "")).upper() == target_asset:
                base_comm += BinanceExecutionClient._to_float(fill.get("commission"), 0.0)
        return max(raw_exec - base_comm, 0.0)

    def cancel_order(
        self,
        symbol: str,
        order_id: str | int | None = None,
        origClientOrderId: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        client_id = origClientOrderId or kwargs.get("orig_client_order_id")
        params: dict[str, Any] = {"symbol": symbol.upper()}
        if order_id is not None:
            params["orderId"] = str(order_id)
        if client_id is not None:
            params["origClientOrderId"] = str(client_id)
        return self._call_signed(self.client.cancel_order, **params)

    def get_order_status(
        self,
        symbol: str,
        order_id: str | int | None = None,
        origClientOrderId: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        client_id = origClientOrderId or kwargs.get("orig_client_order_id")
        params: dict[str, Any] = {"symbol": symbol.upper()}
        if order_id is not None:
            params["orderId"] = str(order_id)
        if client_id is not None:
            params["origClientOrderId"] = str(client_id)
        return self._call_signed(self.client.get_order, **params)

    def get_open_orders(self, symbol: str) -> list[dict[str, Any]]:
        return self._call_signed(self.client.get_open_orders, symbol=symbol.upper())

    @classmethod
    def split_symbol(cls, symbol: str) -> tuple[str, str]:
        upper = symbol.upper()
        for quote in cls.QUOTE_ASSET_SUFFIXES:
            if upper.endswith(quote) and len(upper) > len(quote):
                return upper[: -len(quote)], quote
        raise ValueError(f"Could not infer base/quote assets from symbol {symbol!r}.")

    def get_asset_balance_values(self, asset: str) -> tuple[float, float]:
        try:
            payload = self._call_signed(self.client.get_asset_balance, asset=asset.upper())
            if not payload:
                return 0.0, 0.0
            free = self._to_float(payload.get("free"), 0.0)
            locked = self._to_float(payload.get("locked"), 0.0)
            return free, locked
        except Exception as e:
            logger.error(f"Error al consultar balance de {asset}: {e}")
            return 0.0, 0.0

    @staticmethod
    def _to_float(value: Any, default: float = 0.0) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def floor_to_step(value: float, step: float) -> float:
        if step <= 0:
            return max(value, 0.0)
        d_value = Decimal(str(max(value, 0.0)))
        d_step = Decimal(str(step))
        return float((d_value // d_step) * d_step)

    def get_symbol_filters(self, symbol: str) -> SymbolFilters:
        info = self._call_signed(self.client.get_symbol_info, symbol=symbol.upper())
        if not info:
            raise RuntimeError(f"Could not fetch symbol info for {symbol.upper()}.")

        filter_map = {f.get("filterType"): f for f in info.get("filters", [])}
        lot_size = filter_map.get("LOT_SIZE", {})
        price_filter = filter_map.get("PRICE_FILTER", {})
        min_notional_filter = filter_map.get("MIN_NOTIONAL", {})
        notional_filter = filter_map.get("NOTIONAL", {})

        min_notional = self._to_float(min_notional_filter.get("minNotional"), 0.0)
        if min_notional <= 0:
            min_notional = self._to_float(notional_filter.get("minNotional"), 0.0)

        return SymbolFilters(
            min_qty=self._to_float(lot_size.get("minQty"), 0.0),
            max_qty=self._to_float(lot_size.get("maxQty"), 0.0),
            step_size=self._to_float(lot_size.get("stepSize"), 0.0),
            min_notional=min_notional,
            min_price=self._to_float(price_filter.get("minPrice"), 0.0),
            max_price=self._to_float(price_filter.get("maxPrice"), 0.0),
            tick_size=self._to_float(price_filter.get("tickSize"), 0.0),
        )

    def normalize_quantity(self, quantity: float, filters: SymbolFilters) -> float:
        qty = max(quantity, 0.0)
        if filters.max_qty > 0:
            qty = min(qty, filters.max_qty)
        if filters.step_size > 0:
            qty = self.floor_to_step(qty, filters.step_size)
        return max(qty, 0.0)

    @staticmethod
    def quantity_is_valid(quantity: float, filters: SymbolFilters) -> bool:
        if quantity <= 0:
            return False
        if filters.min_qty > 0 and quantity < filters.min_qty:
            return False
        if filters.max_qty > 0 and quantity > filters.max_qty:
            return False
        return True

    @staticmethod
    def notional_is_valid(quantity: float, price: float, filters: SymbolFilters) -> bool:
        if quantity <= 0 or price <= 0:
            return False
        if filters.min_notional > 0 and (quantity * price) < filters.min_notional:
            return False
        return True
