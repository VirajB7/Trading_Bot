"""Explicitly synthetic T4 fixtures; no credentials, network, or real lot-size claims."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from data.series import SessionWindow
from models import IST, Candle, Timeframe


@pytest.fixture
def start() -> datetime:
    return datetime(2026, 11, 25, 9, 15, tzinfo=IST)


@pytest.fixture
def windows(start: datetime) -> tuple[SessionWindow, ...]:
    return (SessionWindow(start, start + timedelta(minutes=10)),)


@pytest.fixture
def make_bars(start: datetime) -> Callable[..., list[Candle]]:
    def make(symbol: str = "SPOT", count: int = 10, offset: int = 0) -> list[Candle]:
        return [
            Candle(
                symbol,
                Timeframe.M1,
                start + timedelta(minutes=i + offset),
                Decimal(100 + i),
                Decimal(103 + i),
                Decimal(98 + i),
                Decimal(101 + i),
                volume=10 + i,
            )
            for i in range(count)
        ]

    return make
