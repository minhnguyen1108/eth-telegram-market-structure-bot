from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from urllib.parse import urlencode
from uuid import uuid4

import requests

from src.binance_client import Candle

GRANULARITY_MINUTES = {"5m": 5, "15m": 15, "1H": 60, "4H": 240, "1D": 1440}


def fetch_bitget_candles(
    symbol: str,
    granularity: str,
    *,
    limit: int = 200,
    base_url: str = "https://api.bitget.com",
    product_type: str = "USDT-FUTURES",
) -> list[Candle]:
    """Public futures candles (no auth), oldest first, closed candles only."""
    if granularity not in GRANULARITY_MINUTES:
        raise ValueError(f"Unsupported Bitget granularity: {granularity}")
    response = requests.get(
        f"{base_url.rstrip('/')}/api/v2/mix/market/candles",
        params={"symbol": symbol, "productType": product_type, "granularity": granularity, "limit": limit},
        timeout=30,
    )
    response.raise_for_status()
    data = response.json()
    if data.get("code") != "00000":
        raise RuntimeError(f"Bitget candles error {data.get('code')}: {data.get('msg')}")

    interval = timedelta(minutes=GRANULARITY_MINUTES[granularity])
    now = datetime.now(UTC)
    candles = []
    for row in data.get("data") or []:
        open_time = datetime.fromtimestamp(int(row[0]) / 1000, tz=UTC)
        close_time = open_time + interval - timedelta(milliseconds=1)
        if close_time > now:  # drop the candle that is still forming
            continue
        candles.append(
            Candle(open_time, float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5]), close_time)
        )
    return sorted(candles, key=lambda candle: candle.open_time)


@dataclass(frozen=True)
class BitgetOrderResult:
    order_id: str | None
    client_oid: str
    raw_response: dict


class BitgetClient:
    def __init__(
        self,
        *,
        api_key: str,
        api_secret: str,
        passphrase: str,
        base_url: str = "https://api.bitget.com",
    ) -> None:
        self.api_key = api_key
        self.api_secret = api_secret
        self.passphrase = passphrase
        self.base_url = base_url.rstrip("/")

    def _sign(self, timestamp: str, method: str, request_path: str, body: str = "") -> str:
        payload = f"{timestamp}{method.upper()}{request_path}{body}"
        digest = hmac.new(self.api_secret.encode(), payload.encode(), hashlib.sha256).digest()
        return base64.b64encode(digest).decode()

    def _headers(self, method: str, request_path: str, body: str = "") -> dict[str, str]:
        timestamp = str(int(time.time() * 1000))
        return {
            "ACCESS-KEY": self.api_key,
            "ACCESS-SIGN": self._sign(timestamp, method, request_path, body),
            "ACCESS-TIMESTAMP": timestamp,
            "ACCESS-PASSPHRASE": self.passphrase,
            "Content-Type": "application/json",
            "locale": "en-US",
        }

    def _get(self, request_path: str, params: dict[str, str]) -> dict:
        # Bitget signs GET requests over the path plus the exact query string that is sent.
        query = urlencode(params)
        signed_path = f"{request_path}?{query}" if query else request_path
        response = requests.get(
            f"{self.base_url}{signed_path}",
            headers=self._headers("GET", signed_path),
            timeout=30,
        )
        return self._parse(response)

    def _post(self, request_path: str, payload: dict) -> dict:
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        response = requests.post(
            f"{self.base_url}{request_path}",
            headers=self._headers("POST", request_path, body),
            data=body.encode("utf-8"),
            timeout=30,
        )
        return self._parse(response)

    @staticmethod
    def _parse(response: requests.Response) -> dict:
        try:
            data = response.json()
        except ValueError:
            data = {}
        if response.status_code >= 400:
            code = data.get("code", response.status_code)
            message = data.get("msg") or response.text
            raise RuntimeError(f"Bitget HTTP {response.status_code} error {code}: {message}")
        if data.get("code") != "00000":
            raise RuntimeError(f"Bitget API error {data.get('code')}: {data.get('msg')}")
        return data

    def _format_price(self, price: float, tick: str = "0.01") -> str:
        tick_value = Decimal(tick)
        rounded = (Decimal(str(price)) / tick_value).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * tick_value
        decimals = max(0, -tick_value.as_tuple().exponent)
        return f"{rounded:.{decimals}f}"

    def set_leverage(self, *, symbol: str, product_type: str, margin_coin: str, leverage: str) -> dict:
        payload = {
            "symbol": symbol,
            "productType": product_type,
            "marginCoin": margin_coin,
            "leverage": leverage,
        }
        return self._post("/api/v2/mix/account/set-leverage", payload)

    def place_market_order(
        self,
        *,
        symbol: str,
        side: str,
        size: str,
        product_type: str,
        margin_mode: str,
        margin_coin: str,
        take_profit: float,
        stop_loss: float,
        client_oid_prefix: str,
    ) -> BitgetOrderResult:
        client_oid = f"{client_oid_prefix}-{uuid4().hex[:12]}"
        payload = {
            "symbol": symbol,
            "productType": product_type,
            "marginMode": margin_mode,
            "marginCoin": margin_coin,
            "size": size,
            "side": "buy" if side == "LONG" else "sell",
            "tradeSide": "open",
            "orderType": "market",
            "clientOid": client_oid,
            "presetStopSurplusPrice": self._format_price(take_profit),
            "presetStopLossPrice": self._format_price(stop_loss),
        }
        data = self._post("/api/v2/mix/order/place-order", payload)
        order_data = data.get("data") or {}
        return BitgetOrderResult(
            order_id=order_data.get("orderId"),
            client_oid=order_data.get("clientOid") or client_oid,
            raw_response=data,
        )

    # --- Order management used by the XAU live executor (hedge position mode) ---

    def get_account(self, *, symbol: str, product_type: str, margin_coin: str) -> dict:
        """Futures account of one margin coin: accountEquity, posMode, isolated/crossed leverage."""
        data = self._get(
            "/api/v2/mix/account/account",
            {"symbol": symbol, "productType": product_type, "marginCoin": margin_coin},
        )
        return data.get("data") or {}

    def place_order(
        self,
        *,
        symbol: str,
        product_type: str,
        margin_mode: str,
        margin_coin: str,
        size: float,
        hold_side: str,
        trade_side: str,
        client_oid: str,
        price: float | None = None,
    ) -> BitgetOrderResult:
        """Hedge mode order without preset TP/SL: limit when price is given, market otherwise.

        Bitget hedge mode uses the position direction as `side` for both opening and closing,
        so closing a long is side=buy + tradeSide=close.
        """
        payload = {
            "symbol": symbol,
            "productType": product_type,
            "marginMode": margin_mode,
            "marginCoin": margin_coin,
            "size": format_size(size),
            "side": "buy" if hold_side == "long" else "sell",
            "tradeSide": trade_side,
            "orderType": "market" if price is None else "limit",
            "clientOid": client_oid,
        }
        if price is not None:
            payload["price"] = self._format_price(price)
            payload["force"] = "gtc"
        data = self._post("/api/v2/mix/order/place-order", payload)
        order_data = data.get("data") or {}
        return BitgetOrderResult(
            order_id=order_data.get("orderId"),
            client_oid=order_data.get("clientOid") or client_oid,
            raw_response=data,
        )

    def get_order(self, *, symbol: str, product_type: str, order_id: str) -> dict:
        """Order detail: state (live/partially_filled/filled/canceled), baseVolume, priceAvg."""
        data = self._get(
            "/api/v2/mix/order/detail",
            {"symbol": symbol, "productType": product_type, "orderId": order_id},
        )
        return data.get("data") or {}

    def cancel_order(self, *, symbol: str, product_type: str, margin_coin: str, order_id: str) -> dict:
        return self._post(
            "/api/v2/mix/order/cancel-order",
            {"symbol": symbol, "productType": product_type, "marginCoin": margin_coin, "orderId": order_id},
        )

    def place_tpsl(
        self,
        *,
        symbol: str,
        product_type: str,
        margin_coin: str,
        plan_type: str,
        trigger_price: float,
        hold_side: str,
        size: float,
        client_oid: str,
    ) -> str | None:
        """Size-bound TP (profit_plan) or SL (loss_plan) that closes at market when triggered.

        Size-bound plans only close this leg, so two legs sharing one hedge position stay independent.
        """
        data = self._post(
            "/api/v2/mix/order/place-tpsl-order",
            {
                "marginCoin": margin_coin,
                "productType": product_type,
                "symbol": symbol,
                "planType": plan_type,
                "triggerPrice": self._format_price(trigger_price),
                "triggerType": "fill_price",
                "holdSide": hold_side,
                "size": format_size(size),
                "clientOid": client_oid,
            },
        )
        return (data.get("data") or {}).get("orderId")

    def modify_tpsl(
        self, *, symbol: str, product_type: str, margin_coin: str, order_id: str, trigger_price: float, size: float
    ) -> dict:
        return self._post(
            "/api/v2/mix/order/modify-tpsl-order",
            {
                "orderId": order_id,
                "marginCoin": margin_coin,
                "productType": product_type,
                "symbol": symbol,
                "triggerPrice": self._format_price(trigger_price),
                "triggerType": "fill_price",
                "size": format_size(size),
            },
        )

    def cancel_plan(self, *, symbol: str, product_type: str, margin_coin: str, order_id: str, plan_type: str) -> dict:
        return self._post(
            "/api/v2/mix/order/cancel-plan-order",
            {
                "symbol": symbol,
                "productType": product_type,
                "marginCoin": margin_coin,
                "orderId": order_id,
                "planType": plan_type,
            },
        )

    def pending_tpsl_ids(self, *, symbol: str, product_type: str) -> set[str]:
        """Order ids of every TP/SL plan still waiting to trigger on this symbol."""
        data = self._get(
            "/api/v2/mix/order/orders-plan-pending",
            {"planType": "profit_loss", "productType": product_type, "symbol": symbol, "limit": "100"},
        )
        entries = (data.get("data") or {}).get("entrustedList") or []
        return {str(entry["orderId"]) for entry in entries if entry.get("orderId")}


def format_size(size: float, step: str = "0.01") -> str:
    """Round a base-coin size DOWN to the contract step, so sizing never exceeds the intended risk."""
    step_value = Decimal(step)
    rounded = (Decimal(str(size)) / step_value).quantize(Decimal("1"), rounding=ROUND_DOWN) * step_value
    decimals = max(0, -step_value.as_tuple().exponent)
    return f"{rounded:.{decimals}f}"
