from __future__ import annotations

import json
import tempfile
import threading
import unittest
from dataclasses import replace
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import numpy as np
import pandas as pd

from bot.config import BotConfig
from bot.fehu_control_app import (
    _OVERVIEW_BAL_CACHE,
    _RADAR_CACHE,
    is_authorized_local_or_lan,
)
from bot.institutional_portal import InstitutionalPortalHandler


def _synthetic_klines(n: int = 230) -> pd.DataFrame:
    prices = np.linspace(100.0, 108.0, n)
    return pd.DataFrame(
        {
            "open_time": pd.date_range("2026-01-01", periods=n, freq="4h", tz="UTC"),
            "open": prices - 0.3,
            "high": prices + 0.8,
            "low": prices - 0.8,
            "close": prices,
            "volume": np.full(n, 1500.0),
        }
    )


class TestFehuControlApp(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        tmp_path = Path(self._tmpdir.name)
        self.db_path = str(tmp_path / "test_fehu.sqlite3")
        self.log_path = str(tmp_path / "test_bot.log")
        Path(self.log_path).write_text("2026-11-30 INFO Boot ok\n", encoding="utf-8")

        self.cfg = replace(
            BotConfig.from_env(),
            binance_api_key="test_key",
            binance_api_secret="test_secret",
            use_testnet=True,
            active_symbols="BTCUSDT,ETHUSDT",
            ibkr_symbols="SPY,QQQ",
            event_db_path=self.db_path,
            log_file=self.log_path,
            binance_square_enabled=False,
            binance_square_dry_run=True,
        )
        _OVERVIEW_BAL_CACHE["ts"] = 0.0
        _OVERVIEW_BAL_CACHE["data"] = None
        _RADAR_CACHE["ts"] = 0.0
        _RADAR_CACHE["data"] = None

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), InstitutionalPortalHandler)
        self.httpd.cfg = self.cfg  # type: ignore[attr-defined]
        self.port = self.httpd.server_address[1]
        self.server_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.server_thread.start()
        self.base_url = f"http://127.0.0.1:{self.port}"

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._tmpdir.cleanup()

    def _get(self, path: str) -> tuple[int, str, bytes]:
        with urlopen(f"{self.base_url}{path}", timeout=5) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read()

    def _post_json(self, path: str, payload: dict) -> tuple[int, dict]:
        req = Request(
            f"{self.base_url}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_ip_authorization_guard(self) -> None:
        self.assertTrue(is_authorized_local_or_lan("127.0.0.1"))
        self.assertTrue(is_authorized_local_or_lan("::1"))
        self.assertTrue(is_authorized_local_or_lan("192.168.18.5"))
        self.assertTrue(is_authorized_local_or_lan("10.0.0.24"))
        self.assertFalse(is_authorized_local_or_lan("8.8.8.8"))
        self.assertFalse(is_authorized_local_or_lan("1.1.1.1"))
        self.assertFalse(is_authorized_local_or_lan(""))

    def test_pwa_shell_and_backward_compatibility_routes(self) -> None:
        status_f, ctype_f, body_f = self._get("/fehu")
        self.assertEqual(status_f, 200)
        self.assertIn("text/html", ctype_f)
        self.assertIn("Proyecto Fehu", body_f.decode("utf-8"))

        status_m, ctype_m, body_m = self._get("/manifest.webmanifest")
        self.assertEqual(status_m, 200)
        self.assertIn("manifest+json", ctype_m)
        manifest = json.loads(body_m.decode("utf-8"))
        self.assertEqual(manifest["start_url"], "/fehu")

        status_sw, ctype_sw, _ = self._get("/sw.js")
        self.assertEqual(status_sw, 200)
        self.assertIn("javascript", ctype_sw)

        status_ic, ctype_ic, body_ic = self._get("/fehu-icon.svg")
        self.assertEqual(status_ic, 200)
        self.assertIn("image/svg+xml", ctype_ic)
        self.assertIn("<svg", body_ic.decode("utf-8"))

        # Backward compatibility for / and /admin
        status_root, _, body_root = self._get("/")
        self.assertEqual(status_root, 200)
        self.assertIn("ArcaFid Quantitative", body_root.decode("utf-8"))

        status_adm, _, body_adm = self._get("/admin")
        self.assertEqual(status_adm, 200)
        self.assertIn("TERMINAL OPERATIVO", body_adm.decode("utf-8"))

    @patch("bot.fehu_control_app._fetch_cached_balances")
    def test_overview_and_governance_actions(self, mock_bal) -> None:
        mock_bal.return_value = {
            "balances": [{"asset": "USDT", "free": 12.5, "locked": 0.0, "usd_est": 12.5}],
            "total_usdt_est": 100.5,
            "earn": {"usdt_flexible": 88.0, "apr_pct": 1.38, "write_enabled": True},
            "updated_at": "2026-11-30T00:00:00Z",
        }

        # Pause entries
        code_p, res_p = self._post_json("/api/fehu/action", {"action": "pause"})
        self.assertEqual(code_p, 200)
        self.assertTrue(res_p["ok"])
        self.assertTrue(res_p["paused"])

        status_ov, _, body_ov = self._get("/api/fehu/overview")
        self.assertEqual(status_ov, 200)
        ov = json.loads(body_ov.decode("utf-8"))
        self.assertTrue(ov["governance"]["admin_paused"])
        self.assertAlmostEqual(ov["wallet"]["total_usdt_est"], 100.5)

        # Resume entries & reset circuit breaker
        code_r, res_r = self._post_json("/api/fehu/action", {"action": "resume"})
        self.assertEqual(code_r, 200)
        self.assertFalse(res_r["paused"])

        code_cb, res_cb = self._post_json("/api/fehu/action", {"action": "reset_circuit_breaker"})
        self.assertEqual(code_cb, 200)
        self.assertTrue(res_cb["ok"])

        # GET on /api/fehu/action returns graceful metadata
        status_ga, _, body_ga = self._get("/api/fehu/action")
        self.assertEqual(status_ga, 200)
        self.assertEqual(json.loads(body_ga.decode("utf-8"))["method_required"], "POST")

    @patch("bot.fehu_control_app.HuggingFaceSentimentEngine.fetch_latest_sentiment")
    @patch("bot.fehu_control_app.HighROIScreener.get_top_movers")
    @patch("bot.fehu_control_app.HighROIScreener.get_btc_macro")
    def test_square_preview_and_external_ip_rejection(self, mock_btc, mock_movers, mock_sent) -> None:
        mock_btc.return_value = {"price": 94500.0, "change_pct": 2.4}
        mock_movers.return_value = [{"symbol": "SOL", "change_pct": 6.2, "price": 195.0}]
        mock_sent.return_value = {"label": "Bullish", "score": 0.72}

        code_sq, res_sq = self._post_json("/api/fehu/action", {"action": "square_preview"})
        self.assertEqual(code_sq, 200)
        self.assertTrue(res_sq["ok"])
        self.assertGreater(res_sq["chars"], 40)

        with patch("bot.fehu_control_app.is_authorized_local_or_lan", return_value=False):
            code_403, res_403 = self._post_json("/api/fehu/action", {"action": "pause"})
            self.assertEqual(code_403, 403)
            self.assertFalse(res_403["ok"])

    @patch("bot.fehu_control_app.YFinanceDataEngine.get_klines")
    @patch("bot.fehu_control_app.BinanceDataClient.get_klines")
    def test_radar_endpoint(self, mock_b_klines, mock_yf_klines) -> None:
        mock_b_klines.return_value = _synthetic_klines(230)
        mock_yf_klines.return_value = _synthetic_klines(130)

        status_rd, _, body_rd = self._get("/api/fehu/radar?force=1")
        self.assertEqual(status_rd, 200)
        radar = json.loads(body_rd.decode("utf-8"))
        self.assertEqual(len(radar["crypto"]), 2)
        self.assertEqual(len(radar["equities"]), 2)
        self.assertEqual(radar["crypto"][0]["symbol"], "BTCUSDT")


if __name__ == "__main__":
    unittest.main()
