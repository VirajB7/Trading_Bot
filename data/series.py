"""Align fixed instrument series and aggregate completed spot candles."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, time

from data.storage import DataError
from models import Candle, SynchronizedMinuteBar, Timeframe, ensure_ist

MINUTE = Timeframe.M1.delta
FIVE_MINUTES = Timeframe.M5.delta


@dataclass(frozen=True)
class SessionWindow:
    """An explicitly requested regular-session interval [start, end).

    Callers obtain dates from the historical exchange calendar. Distinct windows
    must not overlap; gaps and nights between windows are never expected bars.
    """

    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        start, end = ensure_ist(self.start), ensure_ist(self.end)
        if (
            start >= end
            or start.date() != end.date()
            or any(t.second or t.microsecond for t in (start, end))
            or start.time() < time(9, 15)
            or end.time() > time(15, 30)
        ):
            raise DataError("Require a minute-aligned regular-session window")
        object.__setattr__(self, "start", start)
        object.__setattr__(self, "end", end)


def _ordered_windows(
    windows: Sequence[SessionWindow], *, five_minute_aligned: bool = False
) -> list[SessionWindow]:
    ordered = sorted(windows, key=lambda window: window.start)
    for previous, current in zip(ordered, ordered[1:], strict=False):
        if current.start < previous.end:
            raise DataError("Session windows overlap")
    if five_minute_aligned and any(w.start.minute % 5 or w.end.minute % 5 for w in ordered):
        raise DataError("Session window bounds must align with five-minute bars")
    return ordered


def _labels(windows: Sequence[SessionWindow], timeframe: Timeframe) -> Iterator[datetime]:
    step = timeframe.delta
    for window in windows:
        label = window.start
        while label < window.end:
            yield label
            label += step


def _group_minutes(start: datetime) -> Iterator[datetime]:
    return (start + offset * MINUTE for offset in range(Timeframe.M5.minutes))


def _scan_minutes(
    candles: Sequence[Candle], symbol: str
) -> tuple[dict[datetime, Candle], set[datetime]]:
    """Validate rows and retain the first candle and conflict labels for each timestamp."""
    if not symbol.strip():
        raise DataError("Expected symbol must be non-empty")
    index: dict[datetime, Candle] = {}
    conflicts: set[datetime] = set()
    for candle in candles:
        if candle.symbol != symbol or candle.timeframe is not Timeframe.M1:
            raise DataError("Expected one-minute candles for the specified symbol")
        label = candle.timestamp
        if label.utcoffset() is None or label.second or label.microsecond:
            raise DataError("Expected a timezone-aware minute label")
        if index.setdefault(label, candle) != candle:
            conflicts.add(label)
    return index, conflicts


def _index_minutes(
    candles: Sequence[Candle], symbol: str, expected: set[datetime]
) -> dict[datetime, Candle]:
    index, conflicts = _scan_minutes(candles, symbol)
    if conflicts:
        raise DataError("Conflicting candles for the same minute")
    if not index.keys() <= expected:
        raise DataError("Candle lies outside the requested windows")
    return index


def synchronize_minutes(
    spot: Sequence[Candle],
    ce: Sequence[Candle],
    pe: Sequence[Candle],
    *,
    windows: Sequence[SessionWindow],
    spot_symbol: str,
    ce_symbol: str,
    pe_symbol: str,
) -> list[SynchronizedMinuteBar]:
    """Align sorted session minutes, including wholly missing minutes, without fill.

    Validate M1, minute alignment, exact frozen symbols, window membership, and
    distinct CE/PE IDs. Collapse equal duplicates; reject conflicting duplicates
    and overlapping windows with DataError. Unsorted valid input is accepted.
    Empty windows+series yields []; input outside windows raises DataError.
    """
    if ce_symbol == pe_symbol:
        raise DataError("CE and PE symbols must differ")
    labels = list(_labels(_ordered_windows(windows), Timeframe.M1))
    expected = set(labels)
    spot_index = _index_minutes(spot, spot_symbol, expected)
    ce_index = _index_minutes(ce, ce_symbol, expected)
    pe_index = _index_minutes(pe, pe_symbol, expected)
    return [
        SynchronizedMinuteBar(
            label, spot_index.get(label), ce_index.get(label), pe_index.get(label)
        )
        for label in labels
    ]


@dataclass(frozen=True)
class AggregationResult:
    """Only complete M5 candles; closed incomplete group starts are reported."""

    bars: tuple[Candle, ...]
    incomplete_starts: tuple[datetime, ...]


def aggregate_spot_five_minutes(
    spot: Sequence[Candle],
    *,
    windows: Sequence[SessionWindow],
    symbol: str,
    as_of: datetime,
) -> AggregationResult:
    """Aggregate 09:15-anchored M1 groups, only when group close_time <= as_of.

    Output OHLCV = first open, max high, min low, last close, sum volume.
    Spot OI is None. Incomplete closed groups are omitted and reported. Pending
    groups are neither returned nor labeled missing. Never bridge sessions.
    Validation matches synchronization; windows must also have M5-aligned bounds.
    """
    try:
        cutoff = ensure_ist(as_of, "as_of")
    except ValueError as exc:
        raise DataError(str(exc)) from exc
    ordered = _ordered_windows(windows, five_minute_aligned=True)
    index = _index_minutes(spot, symbol, set(_labels(ordered, Timeframe.M1)))
    bars: list[Candle] = []
    incomplete: list[datetime] = []
    for start in _labels(ordered, Timeframe.M5):
        if start + FIVE_MINUTES > cutoff:
            break
        group = [index[label] for label in _group_minutes(start) if label in index]
        if len(group) < Timeframe.M5.minutes:
            incomplete.append(start)
            continue
        bars.append(
            Candle(
                symbol=symbol,
                timeframe=Timeframe.M5,
                timestamp=start,
                open=group[0].open,
                high=max(bar.high for bar in group),
                low=min(bar.low for bar in group),
                close=group[-1].close,
                volume=sum(bar.volume for bar in group),
            )
        )
    return AggregationResult(tuple(bars), tuple(incomplete))
