import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from bot.config import BotConfig
from bot.main import _autotune_oos_is_acceptable
from bot.risk import RiskManager
from bot.telemetry import prune_old_hold_events
from bot.vip_signal_bot import TelegramVIPSalesBot, VIPSignalTracker


class TestGovernanceAndControls(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "test_gov.sqlite3")
        self.cfg = BotConfig(
            event_db_path=self.db_path,
            telegram_enabled=True,
            telegram_bot_token="123456:TESTTOKEN",
            telegram_chat_id="777888",
        )

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    @patch("bot.vip_signal_bot.requests.post")
    def test_admin_telegram_commands_auth_and_pause_resume(self, mock_post) -> None:
        tracker = VIPSignalTracker(self.db_path)
        bot = TelegramVIPSalesBot(self.cfg, tracker)

        # Non-admin user cannot trigger /pausar or /estado
        bot._handle_update({"message": {"chat": {"id": "111222"}, "text": "/pausar", "from": {"first_name": "Guest"}}})
        mock_post.assert_not_called()

        # Admin /pausar persists paused=True
        bot._handle_update({"message": {"chat": {"id": "777888"}, "text": "/pausar", "from": {"first_name": "Admin"}}})
        self.assertTrue(mock_post.called)
        self.assertIn("PAUSADA", mock_post.call_args[1]["json"]["text"])

        # Admin /estado reflects PAUSADO
        mock_post.reset_mock()
        bot._handle_update({"message": {"chat": {"id": "777888"}, "text": "/estado", "from": {"first_name": "Admin"}}})
        self.assertIn("PAUSADO", mock_post.call_args[1]["json"]["text"])

        # Admin /reanudar sets paused=False
        mock_post.reset_mock()
        bot._handle_update({"message": {"chat": {"id": "777888"}, "text": "/reanudar", "from": {"first_name": "Admin"}}})
        self.assertIn("ACTIVA", mock_post.call_args[1]["json"]["text"])
        tracker.engine.dispose()

    def test_walk_forward_oos_gate(self) -> None:
        self.assertFalse(_autotune_oos_is_acceptable({"roi_pct": -1.0, "profit_factor": 1.2, "num_trades": 4}))
        self.assertFalse(_autotune_oos_is_acceptable({"roi_pct": 3.0, "profit_factor": 1.02, "num_trades": 4}))
        self.assertFalse(_autotune_oos_is_acceptable({"roi_pct": 3.0, "profit_factor": 1.5, "num_trades": 1}))
        self.assertTrue(_autotune_oos_is_acceptable({"roi_pct": 4.2, "profit_factor": 1.35, "num_trades": 3}))

    def test_correlated_exposure_guard(self) -> None:
        rm = RiskManager(self.cfg)
        ok, _ = rm.check_correlated_exposure("SOLUSDT", ["BTCUSDT"], max_correlated=2)
        self.assertTrue(ok)
        ok2, reason = rm.check_correlated_exposure("SOLUSDT", ["BTCUSDT", "ETHUSDT"], max_correlated=2)
        self.assertFalse(ok2)
        self.assertIn("max_correlated_exposure_reached", reason)

    def test_prune_old_hold_events_preserves_trades_and_recent_holds(self) -> None:
        conn = sqlite3.connect(self.db_path)
        old_ts = (datetime.now(timezone.utc) - timedelta(days=20)).isoformat()
        recent_ts = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        with conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, mode TEXT, symbol TEXT, event TEXT, payload_json TEXT)"
            )
            conn.execute("INSERT INTO events (ts, mode, symbol, event, payload_json) VALUES (?, 'live', 'BTCUSDT', 'hold', '{}')", (old_ts,))
            conn.execute("INSERT INTO events (ts, mode, symbol, event, payload_json) VALUES (?, 'live', 'BTCUSDT', 'hold', '{}')", (recent_ts,))
            conn.execute("INSERT INTO events (ts, mode, symbol, event, payload_json) VALUES (?, 'live', 'BTCUSDT', 'live_buy', '{}')", (old_ts,))
            conn.execute("INSERT INTO events (ts, mode, symbol, event, payload_json) VALUES (?, 'binance_square', 'BTCUSDT', 'binance_square_published', '{}')", (old_ts,))
        conn.close()

        deleted = prune_old_hold_events(self.db_path, retention_days=14)
        self.assertEqual(deleted, 1)

        conn = sqlite3.connect(self.db_path)
        rows = conn.execute("SELECT event FROM events").fetchall()
        conn.close()
        events_left = [r[0] for r in rows]
        self.assertEqual(sorted(events_left), ["binance_square_published", "hold", "live_buy"])


if __name__ == "__main__":
    unittest.main()
