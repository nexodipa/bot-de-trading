from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import numpy as np
import pandas as pd

from bot.autonomous_equities import AutonomousEquitiesEngine
from bot.config import BotConfig
from bot.credentials_manager import (
    inspect_credentials_status,
    is_strict_loopback,
    read_env_map,
    update_env_credentials,
)
from bot.institutional_portal import InstitutionalPortalHandler


def _intraday_df(n: int = 120) -> pd.DataFrame:
    px = np.linspace(500.0, 520.0, n)
    ts = pd.date_range("2026-11-25 14:30:00", periods=n, freq="15min", tz="UTC")
    return pd.DataFrame(
        {
            "open_time": ts,
            "open": px - 0.5,
            "high": px + 1.2,
            "low": px - 1.0,
            "close": px,
            "volume": np.full(n, 250_000.0),
            "close_time": ts + pd.Timedelta(minutes=14, seconds=59),
        }
    )


class TestAutonomousCredentialsAndLoop(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_env = os.environ.copy()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self.env_file = self.tmp / ".env.test"
        self.db_path = str(self.tmp / "auto.sqlite3")
        self.log_path = str(self.tmp / "auto.log")
        self.env_file.write_text(
            "BINANCE_API_KEY=BIN_TEST_SECRET_KEY_1234567890\n"
            "BINANCE_API_SECRET=BIN_TEST_SECRET_VAL_0987654321\n"
            "TELEGRAM_BOT_TOKEN=TG_SECRET_TOKEN_999888777\n"
            "TELEGRAM_CHAT_ID=12345\n",
            encoding="utf-8",
        )
        self.cfg = replace(
            BotConfig.from_env(),
            event_db_path=self.db_path,
            log_file=self.log_path,
            alpaca_enabled=False,
            ibkr_enabled=False,
        )

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._orig_env)
        self._tmpdir.cleanup()

    def test_zero_secret_leak_and_atomic_env_updates(self) -> None:
        status = inspect_credentials_status(env_path=self.env_file)
        serialized = json.dumps(status)
        self.assertNotIn("BIN_TEST_SECRET_KEY_1234567890", serialized)
        self.assertNotIn("BIN_TEST_SECRET_VAL_0987654321", serialized)
        self.assertNotIn("TG_SECRET_TOKEN_999888777", serialized)

        # Save Alpaca keys + strip newline injection attempt
        res = update_env_credentials(
            {
                "ALPACA_API_KEY": "PK_FAKE_ALPACA_KEY_112233\nINJECTED=evil",
                "ALPACA_API_SECRET": "SK_FAKE_ALPACA_SEC_445566",
                "ALPACA_ENABLED": "true",
                "ALPACA_PAPER": "true",
                "UNALLOWED_RANDOM_KEY": "should_be_ignored",
            },
            env_path=self.env_file,
        )
        self.assertTrue(res["ok"])
        env_map = read_env_map(self.env_file)
        self.assertNotIn("UNALLOWED_RANDOM_KEY", env_map)
        self.assertNotIn("INJECTED", env_map)
        self.assertTrue(env_map["ALPACA_API_KEY"].startswith("PK_FAKE_ALPACA_KEY_112233"))

        # Empty secret field must NOT wipe existing saved key
        update_env_credentials({"ALPACA_API_KEY": "", "ALPACA_PAPER": "false"}, env_path=self.env_file)
        env_after = read_env_map(self.env_file)
        self.assertTrue(env_after["ALPACA_API_KEY"].startswith("PK_FAKE_ALPACA_KEY_112233"))
        self.assertEqual(env_after["ALPACA_PAPER"], "false")

    def test_strict_loopback_guard_on_http_credentials_endpoint(self) -> None:
        self.assertTrue(is_strict_loopback("127.0.0.1"))
        self.assertTrue(is_strict_loopback("::1"))
        self.assertFalse(is_strict_loopback("192.168.18.5"))
        self.assertFalse(is_strict_loopback("8.8.8.8"))

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), InstitutionalPortalHandler)
        httpd.cfg = self.cfg  # type: ignore[attr-defined]
        httpd.env_path = self.env_file  # type: ignore[attr-defined]
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            with urlopen(f"http://127.0.0.1:{port}/api/fehu/credentials", timeout=5) as r:
                body = r.read().decode("utf-8")
                self.assertEqual(r.status, 200)
                self.assertNotIn("BIN_TEST_SECRET_KEY_1234567890", body)

            with patch("bot.credentials_manager.verify_live_connections", return_value={"ok": True, "checks": {"alpaca": {"ok": True}}}):
                req = Request(
                    f"http://127.0.0.1:{port}/api/fehu/credentials",
                    data=json.dumps({"updates": {"ALPACA_ENABLED": "true", "ALPACA_API_KEY": "PK_TEST_12345678", "ALPACA_API_SECRET": "SK_TEST_87654321"}}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(req, timeout=5) as rp:
                    self.assertEqual(rp.status, 200)
                    out = json.loads(rp.read().decode("utf-8"))
                    self.assertTrue(out["ok"])

            # Non-loopback IP (even LAN) must receive HTTP 403 on POST /api/fehu/credentials
            with patch("bot.credentials_manager.is_strict_loopback", return_value=False):
                req_lan = Request(
                    f"http://127.0.0.1:{port}/api/fehu/credentials",
                    data=json.dumps({"updates": {"ALPACA_ENABLED": "false"}}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(HTTPError) as ctx:
                    urlopen(req_lan, timeout=5)
                self.assertEqual(ctx.exception.code, 403)
        finally:
            httpd.shutdown()
            httpd.server_close()

    @patch("bot.autonomous_equities.load_dotenv")
    @patch("bot.autonomous_equities.QuantEngine.evaluate_setup")
    @patch("bot.autonomous_equities.HybridStrategy.generate")
    @patch("bot.alpaca_client.AlpacaCloudBroker.sweep_cash_to_sgov")
    @patch("bot.alpaca_client.AlpacaCloudBroker.place_smart_equity_order")
    @patch("bot.alpaca_client.AlpacaCloudBroker.get_account_status")
    @patch("bot.alpaca_client.AlpacaCloudBroker.get_positions")
    def test_autonomous_equities_cycle_executes_on_nyse_open(
        self,
        mock_pos,
        mock_acct,
        mock_place,
        mock_sgov,
        mock_sig,
        mock_quant,
        _mock_dotenv,
    ) -> None:
        eng = AutonomousEquitiesEngine(self.cfg)
        eng.yf = MagicMock()
        eng.yf.get_klines.return_value = _intraday_df(120)

        mock_pos.return_value = []
        mock_acct.return_value = {"ok": True, "configured": True, "cash_usd": 300.0}
        mock_place.return_value = {"ok": True, "mode": "PAPER_CLOUD", "order_type": "FRACTIONAL_NOTIONAL", "order_id": "ord_1"}
        mock_sgov.return_value = {"ok": True}

        fake_signal = MagicMock()
        fake_signal.action = "buy"
        fake_signal.reason = "trend_breakout"
        mock_sig.return_value = fake_signal

        fake_score = MagicMock()
        fake_score.is_buy_authorized = True
        fake_score.composite = 0.84
        mock_quant.return_value = fake_score

        with patch.dict(
            os.environ,
            {
                "ALPACA_ENABLED": "true",
                "ALPACA_API_KEY": "PK_UNIT_TEST_KEY",
                "ALPACA_API_SECRET": "SK_UNIT_TEST_SEC",
                "ALPACA_SYMBOLS": "SPY",
                "IBKR_ENABLED": "false",
            },
            clear=False,
        ):
            # Wednesday 15:30 UTC == 10:30 AM ET (NYSE Open)
            nyse_open_utc = datetime(2026, 11, 25, 15, 30, tzinfo=timezone.utc)
            res = eng.run_cycle(telemetry=None, now_utc=nyse_open_utc)
            self.assertEqual(res["status"], "completed")
            self.assertEqual(len(res["actions"]), 1)
            self.assertEqual(res["actions"][0]["symbol"], "SPY")
            mock_sgov.assert_called_once()


if __name__ == "__main__":
    unittest.main()
