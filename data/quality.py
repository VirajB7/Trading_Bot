"""Offline data-quality metrics with explicit requested-session denominators."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from data.series import SessionWindow
from data.storage import write_json
from models import Candle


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
    # TODO(user): Compute honest coverage and missing-data metrics (SPEC.md §4, §5).
    # Steps:
    # 1. Validate inputs/windows and build only the requested intraday minute grid.
    # 2. Count raw duplicates/conflicts/unexpected labels for each frozen series.
    # 3. Mark missing or conflicting labels unusable; derive per-series bounds/counts.
    # 4. Intersect usable labels for common coverage and count missing leg pairs.
    # 5. Count incomplete spot M5 groups; calculate a Decimal ratio with empty handling.
    # Hint (Python): sets, intersections, and Decimal(integer) avoid inferred continuity.
    raise NotImplementedError("TODO(user): build_quality_report")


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
