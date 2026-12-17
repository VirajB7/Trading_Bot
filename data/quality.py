"""Offline data-quality metrics with explicit requested-session denominators."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from data.series import SessionWindow, _group_minutes, _labels, _ordered_windows, _scan_minutes
from data.storage import DataError, write_json
from models import Candle, Timeframe


@dataclass(frozen=True)
class SeriesQuality:
    """Counts use unique expected labels; duplicate_rows counts all extra rows.

    conflicting_timestamps counts labels with any unequal rows. Such a label
    counts as missing/unusable as well as conflicting. unexpected_minutes counts
    unique labels outside requested windows; first/last include usable data only.
    """

    observed_minutes: int
    missing_minutes: int
    duplicate_rows: int
    conflicting_timestamps: int
    unexpected_minutes: int
    first_label: datetime | None
    last_close: datetime | None


@dataclass(frozen=True)
class QualityReport:
    """Coverage is explicitly scoped to supplied windows, never full lookback.

    missing_pair_minutes counts requested labels without two usable legs, even
    when spot is also missing. Complete ratio = complete / expected, or zero for
    an empty request. Incomplete spot groups count all closed M5 groups with at
    least one missing/unusable spot minute, including wholly absent groups.
    """

    expected_minutes: int
    spot: SeriesQuality
    ce: SeriesQuality
    pe: SeriesQuality
    complete_minutes: int
    missing_pair_minutes: int
    complete_ratio: Decimal
    first_complete: datetime | None
    last_complete: datetime | None
    incomplete_spot_groups: int


def build_quality_report(
    spot: Sequence[Candle],
    ce: Sequence[Candle],
    pe: Sequence[Candle],
    *,
    windows: Sequence[SessionWindow],
    spot_symbol: str,
    ce_symbol: str,
    pe_symbol: str,
) -> QualityReport:
    """Measure raw inputs before deduplication, preserving evidence of conflicts.

    Windows must have M5-aligned bounds. Reject wrong symbols/timeframes, naive
    or non-minute timestamps, overlapping windows and identical CE/PE IDs with
    DataError. Count out-of-window rows as unexpected rather than rejecting them.
    No forward-fill; no enclosing first/last range is asserted to be continuous.
    """
    if ce_symbol == pe_symbol:
        raise DataError("CE and PE symbols must differ")
    ordered = _ordered_windows(windows, five_minute_aligned=True)
    expected = set(_labels(ordered, Timeframe.M1))
    spot_quality, spot_labels = _measure_series(spot, spot_symbol, expected)
    ce_quality, ce_labels = _measure_series(ce, ce_symbol, expected)
    pe_quality, pe_labels = _measure_series(pe, pe_symbol, expected)
    paired = ce_labels & pe_labels
    complete = paired & spot_labels
    incomplete_groups = sum(
        any(label not in spot_labels for label in _group_minutes(start))
        for start in _labels(ordered, Timeframe.M5)
    )
    return QualityReport(
        expected_minutes=len(expected),
        spot=spot_quality,
        ce=ce_quality,
        pe=pe_quality,
        complete_minutes=len(complete),
        missing_pair_minutes=len(expected) - len(paired),
        complete_ratio=Decimal(len(complete)) / len(expected) if expected else Decimal(0),
        first_complete=min(complete, default=None),
        last_complete=max(complete, default=None),
        incomplete_spot_groups=incomplete_groups,
    )


def _measure_series(
    candles: Sequence[Candle], symbol: str, expected: set[datetime]
) -> tuple[SeriesQuality, set[datetime]]:
    index, conflicts = _scan_minutes(candles, symbol)
    usable = (index.keys() & expected) - conflicts
    last_label = max(usable, default=None)
    return (
        SeriesQuality(
            observed_minutes=len(usable),
            missing_minutes=len(expected) - len(usable),
            duplicate_rows=len(candles) - len(index),
            conflicting_timestamps=len(conflicts),
            unexpected_minutes=len(index.keys() - expected),
            first_label=min(usable, default=None),
            last_close=index[last_label].close_time if last_label is not None else None,
        ),
        usable,
    )


def write_quality_report(path: Path, report: QualityReport) -> None:
    """Write metrics with explicit ISO timestamps and exact Decimal coverage."""
    record = asdict(report)
    for name in ("spot", "ce", "pe"):
        for field in ("first_label", "last_close"):
            value = record[name][field]
            record[name][field] = value.isoformat() if value is not None else None
    for field in ("first_complete", "last_complete"):
        value = record[field]
        record[field] = value.isoformat() if value is not None else None
    write_json(path, record)
