import unittest
from unittest.mock import MagicMock, patch

from bot.binance_client import BinanceExecutionClient, SymbolFilters
from bot.config import BotConfig


class TestIndustryCommonErrors(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = BotConfig(binance_api_key="k", binance_api_secret="s", use_testnet=True)
        self.filters = SymbolFilters(
            min_qty=0.001,
            max_qty=10000.0,
            step_size=0.001,
            min_notional=5.0,
            tick_size=0.01,
            min_price=0.01,
            max_price=1000000.0,
        )

    def test_scientific_notation_and_float_precision_eliminated(self) -> None:
        # 0.00009 in Python str() is '9e-05' -> causes Binance -1100 Illegal characters
        self.assertEqual(BinanceExecutionClient.format_plain_decimal(0.00009), "0.00009")
        self.assertEqual(BinanceExecutionClient.format_plain_decimal(1e-8), "0.00000001")
        # Ultra-fine 8-decimal memecoin step/tick
        micro_filters = SymbolFilters(
            min_qty=1.0, max_qty=1e12, step_size=1.0, min_notional=5.0,
            tick_size=0.00000001, min_price=0.00000001, max_price=1.0,
        )
        with patch("binance.client.Client"):
            exec_client = BinanceExecutionClient(self.cfg)
        self.assertEqual(exec_client.format_price(0.000012349, micro_filters), "0.00001234")

        # Market buy sends clean decimal string, never scientific notation
        exec_client._call_signed = MagicMock(return_value={"status": "FILLED"})
        exec_client.create_market_buy("BTCUSDT", 0.00009)
        sent_qty = exec_client._call_signed.call_args[1]["quantity"]
        self.assertEqual(sent_qty, "0.00009")

    def test_base_asset_fee_deduction_prevents_2010_insufficient_balance(self) -> None:
        # Bought 0.100 SOL without BNB -> Binance deducts 0.0001 SOL fee from base asset
        order = {
            "executedQty": "0.100",
            "fills": [
                {"price": "75.0", "qty": "0.100", "commission": "0.0001", "commissionAsset": "SOL"}
            ],
        }
        net_qty = BinanceExecutionClient.compute_net_filled_qty(order, "SOL", 0.100)
        self.assertAlmostEqual(net_qty, 0.0999, places=6)

        with patch("binance.client.Client"):
            exec_client = BinanceExecutionClient(self.cfg)
        # Normalized to step_size=0.001 -> 0.099 (never 0.100 which fails with -2010!)
        sellable = exec_client.normalize_quantity(net_qty, self.filters)
        self.assertEqual(sellable, 0.099)

        # When fee is paid in BNB, full 0.100 SOL remains sellable
        order_bnb = {
            "executedQty": "0.100",
            "fills": [
                {"price": "75.0", "qty": "0.100", "commission": "0.000015", "commissionAsset": "BNB"}
            ],
        }
        net_bnb = BinanceExecutionClient.compute_net_filled_qty(order_bnb, "SOL", 0.100)
        self.assertEqual(exec_client.normalize_quantity(net_bnb, self.filters), 0.100)

    def test_native_oco_sell_extracts_both_sl_and_tp_ids(self) -> None:
        with patch("binance.client.Client"):
            exec_client = BinanceExecutionClient(self.cfg)
        exec_client._call_signed = MagicMock(
            return_value={
                "orderListId": 555,
                "orderReports": [
                    {"orderId": 9001, "type": "STOP_LOSS_LIMIT"},
                    {"orderId": 9002, "type": "LIMIT_MAKER"},
                ],
            }
        )
        res = exec_client.create_oco_sell(
            symbol="SOLUSDT",
            quantity=0.099,
            take_profit_price=82.50,
            stop_price=72.00,
            stop_limit_price=71.70,
            filters=self.filters,
        )
        self.assertEqual(res["sl_order_id"], "9001")
        self.assertEqual(res["tp_order_id"], "9002")

    @patch("time.sleep")
    def test_http_418_ip_ban_aborts_immediately_and_1003_cools_off(self, mock_sleep) -> None:
        with patch("binance.client.Client"):
            exec_client = BinanceExecutionClient(self.cfg)

        # HTTP 418 IP ban must raise immediately without retrying
        fn_418 = MagicMock(side_effect=RuntimeError("HTTP 418: IP banned until 1700000000"))
        with self.assertRaises(RuntimeError):
            exec_client._call_signed(fn_418)
        self.assertEqual(fn_418.call_count, 1)

        # -1003 Too Many Requests cools off and retries cleanly
        fn_1003 = MagicMock(
            side_effect=[RuntimeError("APIError(code=-1003): Too many requests"), {"ok": True}]
        )
        res = exec_client._call_signed(fn_1003)
        self.assertEqual(res, {"ok": True})
        self.assertEqual(fn_1003.call_count, 2)
        self.assertGreaterEqual(mock_sleep.call_args[0][0], 5.0)


if __name__ == "__main__":
    unittest.main()
