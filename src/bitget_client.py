from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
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

    def _post(self, request_path: str, payload: dict) -> dict:
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        timestamp = str(int(time.time() * 1000))
        headers = {
            "ACCESS-KEY": self.api_key,
            "ACCESS-SIGN": self._sign(timestamp, "POST", request_path, body),
            "ACCESS-TIMESTAMP": timestamp,
            "ACCESS-PASSPHRASE": self.passphrase,
            "Content-Type": "application/json",
            "locale": "en-US",
        }
        response = requests.post(
            f"{self.base_url}{request_path}",
            headers=headers,
            data=body.encode("utf-8"),
            timeout=30,
        )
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
