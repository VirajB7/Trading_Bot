"""Production T4 series interfaces; T3 diagnostics stay unchanged."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, time

from data.storage import DataError
from models import Candle, SynchronizedMinuteBar, ensure_ist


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
    # TODO(user): Synchronize only actual fixed-contract prices (SPEC.md §4).
    # Steps:
    # 1. Sort/check windows and validate the three expected symbols.
    # 2. Index each M1 series, checking symbols, alignment, bounds, and duplicates.
    # 3. Iterate requested minutes separately inside each session window.
    # 4. Build SynchronizedMinuteBar using exact matches or None for every series.
    # Hint (Python): dict.get(timestamp) preserves gaps; timedelta advances minutes.
    raise NotImplementedError("TODO(user): synchronize_minutes")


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
    # TODO(user): Aggregate completed spot candles without lookahead (SPEC.md §2, §4).
    # Steps:
    # 1. Validate the aware cutoff, windows, fixed-symbol M1 inputs, and duplicates.
    # 2. Enumerate five-minute groups separately inside each session window.
    # 3. Ignore groups closing after as_of; report closed groups missing any minute.
    # 4. Reduce each complete group to Decimal OHLC and summed volume, with M5 labels.
    # Hint (Python): min/max/sum on Decimal preserve precision; compare close_time.
    raise NotImplementedError("TODO(user): aggregate_spot_five_minutes")
