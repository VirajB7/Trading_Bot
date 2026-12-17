"""Exchange-date partitions and exact, session-local market data joins."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import NamedTuple

from data.metadata import ContractRecord, TradingCalendar
from data.series import SessionWindow, aggregate_spot_five_minutes, synchronize_minutes
from data.storage import DataError
from models import IST, Candle, SynchronizedMinuteBar

SPOT = "NSE:NIFTY50-INDEX"


class SessionSplit(NamedTuple):
    in_sample: tuple[date, ...]
    out_of_sample: tuple[date, ...]


def split_sessions(sessions: Sequence[date]) -> SessionSplit:
    """Keep at least the last quarter out of sample, rounding the holdout up."""
    days = tuple(sorted(sessions))
    if len(days) < 2 or len(set(days)) != len(days):
        raise ValueError("Split requires at least two distinct sessions and no duplicates")
    cut = len(days) * 3 // 4
    return SessionSplit(days[:cut], days[cut:])


@dataclass(frozen=True)
class ReplayData:
    """Load regular-session M1 rows for exactly one IST date and fixed symbol.

    Return an empty sequence for an absent option series. The calendar can
    extend beyond price coverage for expiry counting. Only requested dates
    are read and warmup never requests option prices.
    """

    calendar: TradingCalendar
    records: Sequence[ContractRecord]
    candles: Callable[[date, str], Sequence[Candle]]


class SessionMarket:
    """Index complete spot bars by close and exact option pairs by minute open."""

    def __init__(self, data: ReplayData, day: date) -> None:
        self.data = data
        self.day = day
        self.window = SessionWindow(
            datetime.combine(day, time(9, 15), IST), datetime.combine(day, time(15, 30), IST)
        )
        self.spot = data.candles(day, SPOT)
        if not self.spot:
            raise DataError(f"No spot data for requested session {day}")
        # Aggregation is independent per bucket. Only the exact close key
        # is released to the indicator stream when the replay clock reaches it.
        grouped = aggregate_spot_five_minutes(
            self.spot, windows=[self.window], symbol=SPOT, as_of=self.window.end
        )
        self.completed = {bar.close_time: bar for bar in grouped.bars}
        self.incomplete = grouped.incomplete_starts
        self._pairs: dict[tuple[str, str], dict[datetime, SynchronizedMinuteBar]] = {}

    def minute(self, ce: str, pe: str, start: datetime) -> SynchronizedMinuteBar:
        """No nearest match, search ahead, or substitution across strikes."""
        key = (ce, pe)
        if key not in self._pairs:
            rows = synchronize_minutes(
                self.spot,
                self.data.candles(self.day, ce),
                self.data.candles(self.day, pe),
                windows=[self.window],
                spot_symbol=SPOT,
                ce_symbol=ce,
                pe_symbol=pe,
            )
            self._pairs[key] = {row.timestamp: row for row in rows}
        return self._pairs[key][start]
