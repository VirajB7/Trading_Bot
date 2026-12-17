"""Synchronous FYERS v3 boundary. Importing execution never authenticates or connects."""

import json
from collections.abc import Mapping
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from fyers_apiv3.fyersModel import FyersModel

Payload = dict[str, Any]


class FyersTransport(Protocol):
    """Native responses, including the full order book and signed position quantities."""

    def stream_key(self, symbol: str) -> str: ...
    def place_multileg_order(self, data: Payload) -> Payload: ...
    def orderbook(self) -> Payload: ...
    def positions(self) -> Payload: ...
    def cancel_order(self, data: Payload) -> Payload: ...
    def exit_positions(self, data: Payload) -> Payload: ...


class FyersSDKTransport:
    """Supply a synchronous FyersModel and symbol -> stream from the NSE FO master."""

    def __init__(self, client: "FyersModel", symbol_streams: Mapping[str, str]) -> None:
        if client.is_async:
            raise ValueError("A synchronous FYERS client is required")
        self.client = client
        self.symbol_streams = symbol_streams

    def stream_key(self, symbol: str) -> str:
        return self.symbol_streams[symbol]

    def place_multileg_order(self, data: Payload) -> Payload:
        # The SDK uses json.dumps and requires JSON numbers. Allow conversion
        # only at serialization, and only when the exact decimal survives.
        legs = {}
        for name, leg in data["legs"].items():
            price = leg["limitPrice"]
            number = json.loads(format(price, "f"))
            if Decimal(json.dumps(number, allow_nan=False)) != price:
                raise ValueError("Limit price cannot be serialized exactly by the SDK")
            legs[name] = {**leg, "limitPrice": number}
        return self.client.place_multileg_order(data={**data, "legs": legs})

    def orderbook(self) -> Payload:
        return self.client.orderbook()

    def positions(self) -> Payload:
        return self.client.positions()

    def cancel_order(self, data: Payload) -> Payload:
        return self.client.cancel_order(data=data)

    def exit_positions(self, data: Payload) -> Payload:
        if not data.get("id"):
            raise ValueError("Refusing an unscoped position exit")
        return self.client.exit_positions(data=data)
