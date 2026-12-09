"""Strict sample response mapping; no provider I/O or trading logic."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal, InvalidOperation

from models import IST, Candle, SynchronizedMinuteBar, Timeframe


class SampleError(ValueError):
    """Safe-to-display sample validation error (never contains raw responses)."""


def integer(value: object) -> int:
    """Accept integral broker numbers, rejecting bools, fractions and non-finite values."""
    try:
        number = decimal(value)
        if number != number.to_integral_value():
            raise SampleError("Expected an integral numeric field")
        return int(number)
    except (OverflowError, ValueError) as exc:
        raise SampleError("Invalid integral numeric field") from exc


def decimal(value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise SampleError("Invalid numeric field")
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise SampleError("Invalid numeric field") from exc
    if not result.is_finite():
        raise SampleError("Non-finite numeric field")
    return result


def map_candles(
    response: Mapping,
    symbol: str,
    timeframe: Timeframe,
) -> list[Candle]:
    """Map FYERS core columns and named OI, retaining raw timestamp labels.

    The shared model interprets labels as opens. This sample's separate evidence
    check must support that convention before the download can pass verification.
    """
    if response.get("s") not in ("ok", "no_data"):
        raise SampleError("Unsuccessful candle response")
    if response.get("symbol", symbol) != symbol:
        raise SampleError("Candle response symbol mismatch")
    expected_resolution = str(timeframe.minutes)
    if str(response.get("resolution", expected_resolution)) != expected_resolution:
        raise SampleError("Candle response resolution mismatch")
    rows = response.get("candles")
    if not isinstance(rows, list):
        raise SampleError("Candle rows must be an array")
    if response["s"] == "no_data" and rows:
        raise SampleError("Nonempty no_data response")
    core = ["timestamp", "open", "high", "low", "close", "volume"]
    columns = response.get("columns", core)
    if (
        not isinstance(columns, list)
        or any(not isinstance(c, str) for c in columns)
        or columns[:6] != core
        or len(set(columns)) != len(columns)
    ):
        raise SampleError("Invalid candle column layout")
    oi_index = columns.index("open_interest") if "open_interest" in columns else None
    result: dict[datetime, Candle] = {}
    for row in rows:
        if not isinstance(row, list) or len(row) != len(columns):
            raise SampleError("Candle row length differs from column layout")
        try:
            timestamp = datetime.fromtimestamp(integer(row[0]), UTC).astimezone(IST)
            if timestamp.second or timestamp.microsecond:
                raise SampleError("Candle timestamp is not minute-aligned")
            if timeframe is Timeframe.M5 and timestamp.minute % 5:
                raise SampleError("Five-minute candle timestamp is not aligned")
            oi = row[oi_index] if oi_index is not None else None
            candle = Candle(
                symbol=symbol,
                timeframe=timeframe,
                timestamp=timestamp,
                open=decimal(row[1]),
                high=decimal(row[2]),
                low=decimal(row[3]),
                close=decimal(row[4]),
                volume=integer(row[5]),
                open_interest=None if oi is None else integer(oi),
            )
        except (ValueError, TypeError, OverflowError, OSError) as exc:
            raise SampleError("Invalid candle row") from exc
        previous = result.get(timestamp)
        if previous is not None and previous != candle:
            raise SampleError("Conflicting duplicate candles")
        result[timestamp] = candle
    return sorted(result.values(), key=lambda bar: bar.timestamp)


def _minute_index(bars: Iterable[Candle]) -> dict[datetime, Candle]:
    index: dict[datetime, Candle] = {}
    symbol = None
    for bar in bars:
        if bar.timeframe is not Timeframe.M1:
            raise SampleError("Synchronization requires one-minute candles")
        if symbol is not None and bar.symbol != symbol:
            raise SampleError("Mixed symbols in a fixed instrument series")
        symbol = bar.symbol
        if bar.timestamp in index and index[bar.timestamp] != bar:
            raise SampleError("Conflicting duplicate candles")
        index[bar.timestamp] = bar
    return index


def synchronize_minutes(
    spot: Iterable[Candle],
    ce: Iterable[Candle],
    pe: Iterable[Candle],
    *,
    start: datetime,
    end: datetime,
) -> list[SynchronizedMinuteBar]:
    """Keep every minute of [start, end), including wholly absent minutes."""
    if start.tzinfo is None or end.tzinfo is None:
        raise SampleError("Sample bounds must be timezone-aware")
    start, end = start.astimezone(IST), end.astimezone(IST)
    if (
        start >= end
        or start.date() != (end - timedelta(minutes=1)).date()
        or start.second
        or start.microsecond
        or end.second
        or end.microsecond
    ):
        raise SampleError("Expected one positive, minute-aligned intraday window")
    indexes = [_minute_index(bars) for bars in (spot, ce, pe)]
    result = []
    timestamp = start
    while timestamp < end:
        result.append(
            SynchronizedMinuteBar(
                timestamp=timestamp,
                spot=indexes[0].get(timestamp),
                ce=indexes[1].get(timestamp),
                pe=indexes[2].get(timestamp),
            )
        )
        timestamp += timedelta(minutes=1)
    return result


def timestamp_evidence(one: list[Candle], five: list[Candle]) -> dict:
    """Diagnostic aggregation for this sample, not the production T4 aggregator."""
    index = _minute_index(one)
    matches = mismatches = incomplete = 0
    for bar in five:
        if bar.timeframe is not Timeframe.M5:
            raise SampleError("Expected five-minute verification candles")
        group = [index.get(bar.timestamp + timedelta(minutes=i)) for i in range(5)]
        if any(item is None for item in group):
            incomplete += 1
            continue
        complete = [item for item in group if item is not None]
        expected = (
            complete[0].open,
            max(item.high for item in complete),
            min(item.low for item in complete),
            complete[-1].close,
            sum(item.volume for item in complete),
        )
        actual = (bar.open, bar.high, bar.low, bar.close, bar.volume)
        if actual == expected:
            matches += 1
        else:
            mismatches += 1
    first_one = min(index, default=None)
    first_five = min((bar.timestamp for bar in five), default=None)
    at_open = (
        first_one is not None
        and first_five is not None
        and first_one == first_five
        and first_one.time() == time(9, 15)
    )
    supported = at_open and matches >= 2 and mismatches == 0
    return {
        "convention": "bar_open_supported" if supported else "unverified",
        "timezone": "Asia/Kolkata",
        "first_1m_label": first_one.isoformat() if first_one else None,
        "first_5m_label": first_five.isoformat() if first_five else None,
        "matching_complete_5m_groups": matches,
        "mismatching_complete_5m_groups": mismatches,
        "incomplete_5m_groups": incomplete,
        "method": "09:15 session boundary plus same-label five-by-one-minute OHLCV",
    }
