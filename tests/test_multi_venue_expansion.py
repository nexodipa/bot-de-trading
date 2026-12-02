from __future__ import annotations

import json
import tempfile
import threading
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.request import Request, urlopen

import numpy as np
import pandas as pd

from bot.alpaca_client import AlpacaCloudBroker
from bot.binance_yield_alpha import CashAndCarryEngine, StablecoinZeroFeeRouter
from bot.config import BotConfig
from bot.darwinex_tracker import CapitalScalingAuditor
from bot.fehu_control_app import _ALPHA_CACHE
from bot.ibkr_client import IBKRClient
from bot.institutional_oracles import InstitutionalOracleHub, clear_oracle_cache
from bot.institutional_portal import InstitutionalPortalHandler


def _daily_df(n: int = 40, base: float = 200.0) -> pd.DataFrame:
    px = np.linspace(base, base * 1.05, n)
    return pd.DataFrame(
        {
            "open_time": pd.date_range("2026-01-01", periods=n, freq="1D", tz="UTC"),
            "open": px - 1.0,
            "high": px + 2.0,
            "low": px - 2.0,
            "close": px,
            "volume": np.full(n, 1_000_000.0),
        }
    )


class TestMultiVenueExpansion(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        tmp = Path(self._tmpdir.name)
        self.db_path = str(tmp / "expansion.sqlite3")
        self.log_path = str(tmp / "expansion.log")
        Path(self.log_path).write_text("ok\n", encoding="utf-8")
        clear_oracle_cache()
        _ALPHA_CACHE["ts"] = 0.0
        _ALPHA_CACHE["data"] = None

        self.cfg = replace(
            BotConfig.from_env(),
            binance_api_key="test_k",
            binance_api_secret="test_s",
            use_testnet=True,
            allow_real_trading=False,
            active_symbols="BTCUSDT,SOLUSDT",
            ibkr_symbols="SPY,QQQ",
            event_db_path=self.db_path,
            log_file=self.log_path,
            ibkr_standby_cash=5000.0,
        )

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_oracle_entry_gate_regimes(self) -> None:
        hub = InstitutionalOracleHub()

        normal_snap = {
            "deribit": {"btc_dvol": {"dvol": 48.0}, "btc_skew": {"put_minus_call_iv_skew": 1.2}},
            "macro": {"vix": 16.5},
            "funding": {"binance_usdm": [{"symbol": "BTCUSDT", "annualized_apy_pct": 11.0}]},
        }
        ok, scale, reason = hub.evaluate_entry_gate("BTCUSDT", snap=normal_snap)
        self.assertTrue(ok)
        self.assertAlmostEqual(scale, 1.0)
        self.assertEqual(reason, "ok")

        # Panic DVOL >= 82 blocks entry
        panic_snap = {
            **normal_snap,
            "deribit": {"btc_dvol": {"dvol": 85.5}, "btc_skew": {"put_minus_call_iv_skew": 8.0}},
        }
        ok_p, scale_p, reason_p = hub.evaluate_entry_gate("BTCUSDT", snap=panic_snap)
        self.assertFalse(ok_p)
        self.assertEqual(scale_p, 0.0)
        self.assertIn("oracle_deribit_dvol_panic", reason_p)

        # Extreme long crowding >= 65% APY blocks entry
        crowd_snap = {
            **normal_snap,
            "funding": {"binance_usdm": [{"symbol": "SOLUSDT", "annualized_apy_pct": 72.4}]},
        }
        ok_c, _, reason_c = hub.evaluate_entry_gate("SOLUSDT", snap=crowd_snap)
        self.assertFalse(ok_c)
        self.assertIn("oracle_extreme_long_crowding", reason_c)

        # Negative funding boosts size modestly (short-squeeze fuel)
        squeeze_snap = {
            **normal_snap,
            "funding": {"binance_usdm": [{"symbol": "BTCUSDT", "annualized_apy_pct": -12.0}]},
        }
        ok_s, scale_s, _ = hub.evaluate_entry_gate("BTCUSDT", snap=squeeze_snap)
        self.assertTrue(ok_s)
        self.assertAlmostEqual(scale_s, 1.10)

    @patch("bot.binance_yield_alpha.MultiVenueFundingOracle.fetch_binance_funding")
    def test_cash_and_carry_scan_dryrun_and_atomic_rollback(self, mock_funding) -> None:
        mock_funding.return_value = [
            {
                "symbol": "SOLUSDT",
                "mark_price": 195.2,
                "index_price": 195.0,
                "basis_pct": 0.102,
                "funding_8h_pct": 0.0300,
                "annualized_apy_pct": 32.85,
            }
        ]
        engine = CashAndCarryEngine(self.cfg)
        opps = engine.scan_opportunities(["SOLUSDT"])
        self.assertEqual(len(opps), 1)
        self.assertTrue(opps[0]["actionable"])
        self.assertAlmostEqual(opps[0]["effective_1x_capital_apy_pct"], 16.43, places=1)

        res_dry = engine.open_delta_neutral("SOLUSDT", total_capital_usdt=100.0, dry_run=True)
        self.assertTrue(res_dry["ok"])
        self.assertEqual(res_dry["mode"], "DRY_RUN_PAPER")
        self.assertEqual(len(engine.list_positions()), 1)

        # Verify atomic rollback if live Perp short fails after Spot BUY fills
        live_cfg = replace(self.cfg, use_testnet=False, allow_real_trading=True)
        live_engine = CashAndCarryEngine(live_cfg)
        fake_exec = MagicMock()
        fake_exec.client.create_order.side_effect = [
            {"executedQty": "0.250"},  # Leg 1 Spot BUY succeeds
            {"executedQty": "0.250"},  # Rollback Spot SELL succeeds
        ]
        fake_exec.client.futures_create_order.side_effect = RuntimeError("Margin insufficient on USD-M")

        res_rb = live_engine.open_delta_neutral(
            "SOLUSDT", total_capital_usdt=100.0, dry_run=False, exec_client=fake_exec
        )
        self.assertFalse(res_rb["ok"])
        self.assertIn("perp_leg_failed_rolled_back", res_rb["reason"])
        self.assertEqual(fake_exec.client.create_order.call_count, 2)
        rollback_call = fake_exec.client.create_order.call_args_list[1]
        self.assertEqual(rollback_call.kwargs["side"], "SELL")

    @patch("bot.binance_yield_alpha.requests.get")
    def test_stablecoin_zero_fee_router(self, mock_get) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = [
            {"symbol": "USDCUSDT", "bidPrice": "0.9999", "askPrice": "1.0000"},
            {"symbol": "FDUSDUSDT", "bidPrice": "0.9982", "askPrice": "0.9984"},
            {"symbol": "BTCUSDT", "bidPrice": "95000.0", "askPrice": "95001.0"},
            {"symbol": "BTCFDUSD", "bidPrice": "95100.0", "askPrice": "95102.0"},
        ]
        mock_get.return_value = mock_resp

        rails = StablecoinZeroFeeRouter.analyze_stablecoin_rails("BTC")
        self.assertTrue(rails["ok"])
        self.assertEqual(rails["best_execution_pair"], "BTCFDUSD")
        self.assertGreater(rails["estimated_savings_bps"], 5.0)
        fdusd_peg = next(p for p in rails["pegs"] if p["pair"] == "FDUSDUSDT")
        self.assertEqual(fdusd_peg["signal"], "BUY_DISCOUNT_PEG")

    @patch("bot.yfinance_engine.YFinanceDataEngine.get_klines")
    def test_ibkr_fractional_adaptive_sgov_wheel_futures_and_flex(self, mock_yf) -> None:
        mock_yf.return_value = _daily_df(45, base=100.40)
        ib_c = IBKRClient(self.cfg)

        # Fractional vs whole-share Adaptive routing
        res_frac = ib_c.buy_bracket("SPY", qty=0.425, entry_ref=580.0, take_profit=610.0, stop_loss=565.0)
        self.assertTrue(res_frac["ok"])
        self.assertTrue(res_frac["fractional"])
        self.assertEqual(res_frac["ib_algo"], "Standard_Fractional")

        res_whole = ib_c.buy_bracket("AAPL", qty=2, entry_ref=230.0, take_profit=245.0, stop_loss=222.0)
        self.assertTrue(res_whole["ok"])
        self.assertFalse(res_whole["fractional"])
        self.assertEqual(res_whole["ib_algo"], "Adaptive")

        # SGOV sweep
        sgov = ib_c.sweep_idle_cash_to_treasury(dry_run=True)
        self.assertTrue(sgov["ok"])
        self.assertEqual(sgov["etf"], "SGOV")
        self.assertGreater(sgov["allocated_usd"], 4000.0)

        # Wheel options & CME Micro-Futures
        wheel = ib_c.evaluate_wheel_candidates(["SPY", "NVDA"])
        self.assertEqual(len(wheel), 2)
        self.assertGreater(wheel[0]["annualized_premium_yield_pct"], 0.0)

        mes = IBKRClient.build_micro_future_spec("MES", now_utc=datetime(2026, 11, 30, tzinfo=timezone.utc))
        self.assertEqual(mes["contract_month"], "202612")
        self.assertTrue(mes["pdt_exempt"])

        # Flex XML parsing
        with patch("requests.get") as mock_flex_http:
            r1 = MagicMock(text="<FlexStatementResponse><Status>Success</Status><ReferenceCode>998877</ReferenceCode></FlexStatementResponse>")
            r2 = MagicMock(text='<FlexQueryResponse><FlexStatements><FlexStatement><EquitySummaryInBase><EquitySummaryByReportDateInBase total="15420.55" cash="1230.10"/></EquitySummaryInBase></FlexStatement></FlexStatements></FlexQueryResponse>')
            mock_flex_http.side_effect = [r1, r2]
            flex_res = ib_c.fetch_flex_statement(token="tok123", query_id="q456")
            self.assertTrue(flex_res["ok"])
            self.assertAlmostEqual(flex_res["net_liquidation_usd"], 15420.55)

    def test_alpaca_smart_orders_and_darwinex_auditor(self) -> None:
        alp = AlpacaCloudBroker(self.cfg)
        # Fractional ticket ($25 on $580 SPY) -> FRACTIONAL_NOTIONAL
        frac_order = alp.place_smart_equity_order("SPY", notional_usd=25.0, entry_ref=580.0, take_profit=610.0, stop_loss=565.0, dry_run=True)
        self.assertTrue(frac_order["ok"])
        self.assertEqual(frac_order["order_type"], "FRACTIONAL_NOTIONAL")
        self.assertEqual(frac_order["payload"]["time_in_force"], "day")

        # Whole-share ticket ($500 on $200 AAPL) -> BRACKET_WHOLE
        brk_order = alp.place_smart_equity_order("AAPL", notional_usd=500.0, entry_ref=200.0, take_profit=220.0, stop_loss=190.0, dry_run=True)
        self.assertTrue(brk_order["ok"])
        self.assertEqual(brk_order["order_type"], "BRACKET_WHOLE")
        self.assertEqual(brk_order["payload"]["order_class"], "bracket")

        auditor = CapitalScalingAuditor(self.cfg)
        readiness = auditor.evaluate_readiness(current_equity_usd=120.0)
        self.assertIn("darwinex", readiness)
        self.assertIn("binance_lead_trader", readiness)
        self.assertAlmostEqual(readiness["binance_lead_trader"]["equity_gap_usd"], 380.0)

    @patch("bot.fehu_control_app._fetch_cached_balances")
    @patch("bot.yfinance_engine.YFinanceDataEngine.get_klines")
    @patch("bot.institutional_oracles.MacroPredictionOracle.fetch_polymarket_macro")
    @patch("bot.institutional_oracles.MultiVenueFundingOracle.fetch_cross_exchange_btc_funding")
    @patch("bot.institutional_oracles.MultiVenueFundingOracle.fetch_binance_funding")
    @patch("bot.institutional_oracles.DeribitVolatilityOracle.fetch_options_skew")
    @patch("bot.institutional_oracles.DeribitVolatilityOracle.fetch_dvol")
    @patch("bot.binance_yield_alpha.StablecoinZeroFeeRouter.analyze_stablecoin_rails")
    def test_http_alpha_endpoint_and_new_actions(
        self,
        mock_rails,
        mock_dvol,
        mock_skew,
        mock_bfund,
        mock_xfund,
        mock_poly,
        mock_yf,
        mock_bal,
    ) -> None:
        mock_bal.return_value = {"balances": [], "total_usdt_est": 95.0, "earn": {"usdt_flexible": 90.0, "apr_pct": 2.1}}
        mock_yf.side_effect = lambda sym, *a, **kw: _daily_df(10, base=18.0) if sym == "^VIX" else _daily_df(45, base=100.40)
        mock_dvol.return_value = {"ok": True, "dvol": 51.2, "regime": "NORMAL"}
        mock_skew.return_value = {"ok": True, "put_call_oi_ratio": 0.82, "put_minus_call_iv_skew": 1.4, "stance": "NEUTRAL_BALANCED"}
        mock_bfund.return_value = [{"symbol": "BTCUSDT", "mark_price": 95050.0, "index_price": 95000.0, "basis_pct": 0.05, "funding_8h_pct": 0.015, "annualized_apy_pct": 16.42, "state": "ATTRACTIVE_CARRY_YIELD"}]
        mock_xfund.return_value = {"binance_apy": 16.42, "bybit_apy": 15.8, "hyperliquid_apy": 18.1, "max_venue_spread_apy_pct": 2.3, "arbitrage_opportunity": False}
        mock_poly.return_value = [{"title": "Fed rate cut at next FOMC?", "yes_prob_pct": 64.5, "volume_usd": 1200000}]
        mock_rails.return_value = {"ok": True, "best_execution_pair": "BTCFDUSD", "estimated_savings_bps": 6.5, "routes": [], "pegs": []}

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), InstitutionalPortalHandler)
        httpd.cfg = self.cfg  # type: ignore[attr-defined]
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            with urlopen(f"http://127.0.0.1:{port}/api/fehu/alpha?force=1", timeout=5) as r:
                self.assertEqual(r.status, 200)
                alpha = json.loads(r.read().decode("utf-8"))
                self.assertTrue(alpha["entry_gate"]["allowed"])
                self.assertEqual(alpha["oracles"]["deribit"]["btc_dvol"]["dvol"], 51.2)

            for act in ("simulate_cash_carry", "ibkr_sgov_sweep_preview", "alpaca_sgov_sweep_preview"):
                req = Request(
                    f"http://127.0.0.1:{port}/api/fehu/action",
                    data=json.dumps({"action": act}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(req, timeout=5) as r_act:
                    self.assertEqual(r_act.status, 200)
                    body_act = json.loads(r_act.read().decode("utf-8"))
                    self.assertTrue(body_act["ok"])
        finally:
            httpd.shutdown()
            httpd.server_close()

    @patch("bot.binance_yield_alpha.requests.get")
    def test_nfp_ism_macro_windows_us10y_trim_and_depeg_exclusion(self, mock_get) -> None:
        from bot.risk import validate_whipsaw_and_macro_guard

        df = _daily_df(25, base=100.0)
        # Expand last candle range > 1.6x ATR14 without bilateral wick
        df.loc[df.index[-1], "open"] = 100.0
        df.loc[df.index[-1], "low"] = 99.8
        df.loc[df.index[-1], "high"] = 109.5
        df.loc[df.index[-1], "close"] = 109.4

        # Friday Dec 4, 2026 13:35 UTC (08:35 AM ET - NFP release)
        ok_nfp, r_nfp = validate_whipsaw_and_macro_guard(df, now_utc=datetime(2026, 12, 4, 13, 35, tzinfo=timezone.utc))
        self.assertFalse(ok_nfp)
        self.assertEqual(r_nfp, "nfp_cpi_macro_shock_window")

        # Thursday Dec 3, 2026 15:05 UTC (10:05 AM ET - ISM Services release)
        ok_ism, r_ism = validate_whipsaw_and_macro_guard(df, now_utc=datetime(2026, 12, 3, 15, 5, tzinfo=timezone.utc))
        self.assertFalse(ok_ism)
        self.assertEqual(r_ism, "ism_macro_shock_window")

        # US10Y >= 5.0% trims size to 0.85x
        hub = InstitutionalOracleHub()
        snap_10y = {
            "deribit": {"btc_dvol": {"dvol": 47.6}, "btc_skew": {"put_minus_call_iv_skew": 0.0}},
            "macro": {"vix": 19.1, "us10y_yield_pct": 5.06},
            "funding": {"binance_usdm": [{"symbol": "BTCUSDT", "annualized_apy_pct": 10.9}]},
        }
        ok_g, scale_g, reason_g = hub.evaluate_entry_gate("BTCUSDT", snap=snap_10y)
        self.assertTrue(ok_g)
        self.assertAlmostEqual(scale_g, 0.85)
        self.assertIn("hawkish_us10y_trim", reason_g)

        # FDUSD at 0.9951 (-48.5 bps) is flagged DEPEG_CAUTION and skipped in favor of BTCUSDC
        mock_resp = MagicMock()
        mock_resp.json.return_value = [
            {"symbol": "USDCUSDT", "bidPrice": "1.0001", "askPrice": "1.0002"},
            {"symbol": "FDUSDUSDT", "bidPrice": "0.9951", "askPrice": "0.9952"},
            {"symbol": "BTCUSDT", "bidPrice": "60000.0", "askPrice": "60001.0"},
            {"symbol": "BTCUSDC", "bidPrice": "60000.0", "askPrice": "60001.5"},
            {"symbol": "BTCFDUSD", "bidPrice": "60290.0", "askPrice": "60291.0"},
        ]
        mock_get.return_value = mock_resp
        rails = StablecoinZeroFeeRouter.analyze_stablecoin_rails("BTC")
        self.assertEqual(rails["best_execution_pair"], "BTCUSDC")
        fdusd_peg = next(p for p in rails["pegs"] if p["pair"] == "FDUSDUSDT")
        self.assertEqual(fdusd_peg["signal"], "DEPEG_CAUTION")


if __name__ == "__main__":
    unittest.main()
