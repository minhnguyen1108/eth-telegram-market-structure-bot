from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.bitget_client import BitgetClient, format_size


class FakeResponse:
    def __init__(self, status_code: int, payload: dict) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)

    def json(self) -> dict:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Client Error", response=self)


class BitgetClientTest(unittest.TestCase):
    def test_place_market_order_rounds_preset_prices_to_cent_tick(self) -> None:
        client = BitgetClient(api_key="key", api_secret="secret", passphrase="pass")

        with patch(
            "src.bitget_client.requests.post",
            return_value=FakeResponse(200, {"code": "00000", "data": {"orderId": "order-1"}}),
        ) as post:
            client.place_market_order(
                symbol="ETHUSDT",
                side="LONG",
                size="0.01",
                product_type="USDT-FUTURES",
                margin_mode="isolated",
                margin_coin="USDT",
                take_profit=3456.789,
                stop_loss=3421.234,
                client_oid_prefix="test",
            )

        payload = post.call_args.kwargs["data"].decode("utf-8")
        self.assertIn('"presetStopSurplusPrice":"3456.79"', payload)
        self.assertIn('"presetStopLossPrice":"3421.23"', payload)
        self.assertNotIn('"presetStopSurplusPrice":"3456.78900000"', payload)

    def test_set_leverage_posts_expected_payload(self) -> None:
        client = BitgetClient(api_key="key", api_secret="secret", passphrase="pass")

        with patch(
            "src.bitget_client.requests.post",
            return_value=FakeResponse(200, {"code": "00000", "data": {"leverage": "4"}}),
        ) as post:
            result = client.set_leverage(
                symbol="ETHUSDT",
                product_type="USDT-FUTURES",
                margin_coin="USDT",
                leverage="4",
            )

        self.assertEqual(result["data"]["leverage"], "4")
        self.assertTrue(post.called)
        self.assertEqual(post.call_args.args[0], "https://api.bitget.com/api/v2/mix/account/set-leverage")
        self.assertEqual(
            post.call_args.kwargs["data"].decode("utf-8"),
            '{"symbol":"ETHUSDT","productType":"USDT-FUTURES","marginCoin":"USDT","leverage":"4"}',
        )

    def test_http_error_includes_bitget_response_body(self) -> None:
        client = BitgetClient(api_key="key", api_secret="secret", passphrase="pass")

        with patch(
            "src.bitget_client.requests.post",
            return_value=FakeResponse(
                400,
                {
                    "code": "40762",
                    "msg": "The order size is greater than the max open size",
                },
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "40762.*max open size"):
                client.place_market_order(
                    symbol="ETHUSDT",
                    side="LONG",
                    size="0.01",
                    product_type="USDT-FUTURES",
                    margin_mode="isolated",
                    margin_coin="USDT",
                    take_profit=3400,
                    stop_loss=3300,
                    client_oid_prefix="test",
                )


    def test_get_signs_path_with_exact_query_string(self) -> None:
        client = BitgetClient(api_key="key", api_secret="secret", passphrase="pass")
        with (
            patch("src.bitget_client.time.time", return_value=1700000000.0),
            patch(
                "src.bitget_client.requests.get",
                return_value=FakeResponse(200, {"code": "00000", "data": {"posMode": "hedge_mode"}}),
            ) as get,
        ):
            account = client.get_account(symbol="XAUUSDT", product_type="USDT-FUTURES", margin_coin="USDT")

        path = "/api/v2/mix/account/account?symbol=XAUUSDT&productType=USDT-FUTURES&marginCoin=USDT"
        self.assertEqual(account["posMode"], "hedge_mode")
        self.assertEqual(get.call_args.args[0], f"https://api.bitget.com{path}")
        expected = client._sign("1700000000000", "GET", path)
        self.assertEqual(get.call_args.kwargs["headers"]["ACCESS-SIGN"], expected)

    def test_hedge_limit_open_and_market_close_payloads(self) -> None:
        client = BitgetClient(api_key="key", api_secret="secret", passphrase="pass")
        ok = FakeResponse(200, {"code": "00000", "data": {"orderId": "1"}})
        common = dict(symbol="XAUUSDT", product_type="USDT-FUTURES", margin_mode="isolated", margin_coin="USDT")
        with patch("src.bitget_client.requests.post", return_value=ok) as post:
            client.place_order(**common, size=3.109, hold_side="short", trade_side="open", client_oid="xau-1-entry",
                               price=3690.404)
            limit_body = post.call_args.kwargs["data"].decode("utf-8")
            client.place_order(**common, size=3.1, hold_side="long", trade_side="close", client_oid="xau-1-close")
            close_body = post.call_args.kwargs["data"].decode("utf-8")

        self.assertIn('"size":"3.10","side":"sell","tradeSide":"open","orderType":"limit"', limit_body)
        self.assertIn('"price":"3690.40","force":"gtc"', limit_body)
        # Hedge mode closes a long with side=buy + tradeSide=close.
        self.assertIn('"side":"buy","tradeSide":"close","orderType":"market"', close_body)
        self.assertNotIn("price", close_body)
        self.assertNotIn("presetStop", limit_body + close_body)

    def test_size_bound_stop_plan_payload(self) -> None:
        client = BitgetClient(api_key="key", api_secret="secret", passphrase="pass")
        ok = FakeResponse(200, {"code": "00000", "data": {"orderId": "plan-9"}})
        with patch("src.bitget_client.requests.post", return_value=ok) as post:
            order_id = client.place_tpsl(symbol="XAUUSDT", product_type="USDT-FUTURES", margin_coin="USDT",
                                         plan_type="loss_plan", trigger_price=3658.184, hold_side="long", size=3.1,
                                         client_oid="xau-1-sl")
        body = post.call_args.kwargs["data"].decode("utf-8")
        self.assertEqual(order_id, "plan-9")
        self.assertIn('"planType":"loss_plan","triggerPrice":"3658.18"', body)
        self.assertIn('"holdSide":"long","size":"3.10"', body)

    def test_format_size_rounds_down_to_step(self) -> None:
        self.assertEqual(format_size(0.4799), "0.47")
        self.assertEqual(format_size(0.009), "0.00")

if __name__ == "__main__":
    unittest.main()
