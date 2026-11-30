import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pandas as pd

from bot.config import BotConfig
from bot.earn_manager import EarnManager
from bot.risk import validate_whipsaw_and_macro_guard
from bot.shadow_tracker import ShadowTracker
from bot.vip_signal_bot import TelegramVIPSalesBot, VIPSignalTracker


class TestFinalFiduciaryShield(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "test_shield.sqlite3")

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_whipsaw_and_fomc_macro_guard(self) -> None:
        # 15 calm baseline candles (ATR ~ 1.0) + 1 clean bullish breakout candle -> OK
        rows = [{"open": 100.0, "high": 100.5, "low": 99.5, "close": 100.2} for _ in range(15)]
        rows.append({"open": 100.2, "high": 102.6, "low": 100.1, "close": 102.5})
        df_clean = pd.DataFrame(rows)
        ok, reason = validate_whipsaw_and_macro_guard(df_clean)
        self.assertTrue(ok, f"Clean breakout rejected: {reason}")

        # Violent two-sided stop-hunt whipsaw candle (range=4.0 > 2.2*ATR, big upper & lower wicks, tiny body=0.2)
        whip_rows = [{"open": 100.0, "high": 100.5, "low": 99.5, "close": 100.2} for _ in range(15)]
        whip_rows.append({"open": 100.0, "high": 102.0, "low": 98.0, "close": 100.1})
        df_whip = pd.DataFrame(whip_rows)
        ok_w, reason_w = validate_whipsaw_and_macro_guard(df_whip)
        self.assertFalse(ok_w)
        self.assertEqual(reason_w, "macro_whipsaw_wick_detected")

        # Wednesday FOMC window (2026-11-25 is Wednesday, 19:05 UTC) with range=2.0 > 1.6*ATR
        fomc_rows = [{"open": 100.0, "high": 100.5, "low": 99.5, "close": 100.2} for _ in range(15)]
        fomc_rows.append({"open": 100.0, "high": 101.8, "low": 99.8, "close": 101.5})
        df_fomc = pd.DataFrame(fomc_rows)
        wed_fomc = datetime(2026, 11, 25, 19, 5, tzinfo=timezone.utc)
        ok_f, reason_f = validate_whipsaw_and_macro_guard(df_fomc, now_utc=wed_fomc)
        self.assertFalse(ok_f)
        self.assertEqual(reason_f, "fomc_macro_volatility_window")

    def test_bnb_fee_reserve_protects_micro_capital_and_tops_up_when_funded(self) -> None:
        cfg = BotConfig(earn_enabled=True)
        client = MagicMock()
        client.get_symbol_ticker.return_value = {"price": "600.0"}
        telemetry = MagicMock()
        em = EarnManager(cfg, client, dry_run=False)

        # Micro account ($7.50 USDT, 0 BNB) via real _free_balance -> client.get_asset_balance
        client.get_asset_balance.side_effect = lambda asset: {"free": "0.0"} if asset == "BNB" else {"free": "7.50"}
        res_micro = em.ensure_bnb_fee_reserve(telemetry=telemetry)
        self.assertEqual(res_micro["action"], "low_bnb_notified")
        client.create_order.assert_not_called()
        telemetry.alert.assert_called_once()

        # Funded account ($50.0 USDT, 0 BNB): executes $5.50 BNB top-up
        client.create_order.return_value = {"executedQty": "0.0091"}
        client.get_asset_balance.side_effect = lambda asset: {"free": "0.0"} if asset == "BNB" else {"free": "50.0"}
        res_topup = em.ensure_bnb_fee_reserve(telemetry=telemetry)
        self.assertEqual(res_topup["action"], "auto_topup_executed")
        client.create_order.assert_called_once()

    @patch("bot.vip_signal_bot.requests.post")
    def test_shadow_tracker_lifecycle_and_admin_telegram_command(self, mock_post) -> None:
        st = ShadowTracker(self.db_path)
        # Open BTCUSDT shadow trade (entry=100, stop=98, take=105, fee=0.001)
        self.assertTrue(st.record_signal("BTCUSDT", "active_momentum", 100.0, 98.0, 105.0, fee_rate=0.001))
        # Duplicate open on same symbol rejected
        self.assertFalse(st.record_signal("BTCUSDT", "active_momentum", 101.0, 99.0, 106.0, fee_rate=0.001))

        # Hit take profit (+5% gross - 0.2% roundtrip fees = +4.8% net)
        closed = st.update_open_trades("BTCUSDT", high=105.5, low=99.5, close=105.0)
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["reason"], "take_profit")
        self.assertAlmostEqual(closed[0]["net_pnl_pct"], 4.80, places=2)

        summary = st.get_summary()
        self.assertEqual(summary["closed_count"], 1)
        self.assertEqual(summary["win_rate_pct"], 100.0)

        # Admin /shadow command responds with real metrics
        cfg = BotConfig(
            event_db_path=self.db_path,
            telegram_enabled=True,
            telegram_bot_token="123:TOK",
            telegram_chat_id="777888",
        )
        tracker = VIPSignalTracker(self.db_path)
        bot = TelegramVIPSalesBot(cfg, tracker)
        bot._handle_update({"message": {"chat": {"id": "777888"}, "text": "/shadow", "from": {"first_name": "Admin"}}})
        self.assertTrue(mock_post.called)
        self.assertIn("SHADOW TRACKER", mock_post.call_args[1]["json"]["text"])
        self.assertIn("100.0%", mock_post.call_args[1]["json"]["text"])
        tracker.engine.dispose()


if __name__ == "__main__":
    unittest.main()
