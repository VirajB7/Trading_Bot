"""Quality denominators, gaps, duplicate evidence, and report serialization."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

from data.quality import QualityReport, SeriesQuality, build_quality_report, write_quality_report
from data.series import SessionWindow
from data.storage import DataError, read_json
from models import Timeframe


def report(spot, ce, pe, windows):
    return build_quality_report(
        spot,
        ce,
        pe,
        windows=windows,
        spot_symbol="SPOT",
        ce_symbol="CE",
        pe_symbol="PE",
    )


def test_complete_coverage_and_exact_decimal_ratio(make_bars, windows):
    result = report(*(make_bars(name) for name in ("SPOT", "CE", "PE")), windows)
    assert result.expected_minutes == result.complete_minutes == 10
    assert result.complete_ratio == Decimal("1") and isinstance(result.complete_ratio, Decimal)
    assert result.missing_pair_minutes == result.incomplete_spot_groups == 0
    assert result.first_complete == windows[0].start
    assert result.last_complete == windows[0].end - timedelta(minutes=1)
    for series in (result.spot, result.ce, result.pe):
        assert series == SeriesQuality(10, 0, 0, 0, 0, windows[0].start, windows[0].end)


def test_internal_gaps_do_not_disappear_inside_first_last_bounds(make_bars, windows):
    spot, ce, pe = (make_bars(name) for name in ("SPOT", "CE", "PE"))
    spot.pop(4)
    ce.pop(2)
    pe.pop(7)
    result = report(spot, ce, pe, windows)
    assert result.expected_minutes == 10
    assert result.complete_minutes == 7
    assert result.complete_ratio == Decimal("0.7")
    assert result.missing_pair_minutes == 2  # Spot-only missing minute is separate.
    assert (
        result.spot.missing_minutes == result.ce.missing_minutes == result.pe.missing_minutes == 1
    )
    assert result.incomplete_spot_groups == 1
    assert result.first_complete == windows[0].start
    assert result.last_complete == windows[0].end - timedelta(minutes=1)


def test_duplicates_conflicts_and_outside_rows_are_reported_without_inflating_coverage(
    make_bars,
    windows,
):
    spot, ce, pe = (make_bars(name) for name in ("SPOT", "CE", "PE"))
    spot.extend([spot[0], spot[0]])
    ce.append(replace(ce[1], close=Decimal("103")))
    pe.append(replace(pe[-1], timestamp=windows[0].end))
    result = report(spot, ce, pe, windows)
    assert result.spot.duplicate_rows == 2
    assert result.spot.conflicting_timestamps == 0
    assert result.spot.observed_minutes == 10
    assert result.ce.duplicate_rows == result.ce.conflicting_timestamps == 1
    assert result.ce.observed_minutes == 9 and result.ce.missing_minutes == 1
    assert result.pe.unexpected_minutes == 1 and result.pe.observed_minutes == 10
    assert result.pe.last_close == windows[0].end
    assert result.complete_minutes == 9 and result.missing_pair_minutes == 1


def test_wholly_absent_windows_and_empty_request_have_defined_metrics(windows):
    absent = report([], [], [], windows)
    assert absent.expected_minutes == absent.missing_pair_minutes == 10
    assert absent.complete_minutes == 0 and absent.complete_ratio == Decimal("0")
    assert absent.incomplete_spot_groups == 2
    assert absent.first_complete is absent.last_complete is None
    assert absent.spot.first_label is absent.spot.last_close is None
    assert absent.spot.missing_minutes == 10
    empty = report([], [], [], [])
    assert empty.expected_minutes == empty.complete_minutes == empty.missing_pair_minutes == 0
    assert empty.incomplete_spot_groups == 0 and empty.complete_ratio == Decimal("0")


def test_disjoint_sessions_exclude_overnights_from_denominator(make_bars, windows):
    tomorrow = SessionWindow(
        windows[0].start + timedelta(days=1), windows[0].end + timedelta(days=1)
    )
    result = report(*(make_bars(name) for name in ("SPOT", "CE", "PE")), [tomorrow, windows[0]])
    assert result.expected_minutes == 20 and result.complete_minutes == 10
    assert result.complete_ratio == Decimal("0.5") and result.incomplete_spot_groups == 2


def test_conflicting_spot_is_unusable_in_aggregation_metrics(make_bars, windows):
    spot, ce, pe = (make_bars(name) for name in ("SPOT", "CE", "PE"))
    spot.append(replace(spot[0], close=Decimal("102")))
    result = report(spot, ce, pe, windows)
    assert result.complete_minutes == 9
    assert result.spot.missing_minutes == 1 and result.spot.conflicting_timestamps == 1
    assert result.first_complete == windows[0].start + timedelta(minutes=1)
    assert result.incomplete_spot_groups == 1 and result.missing_pair_minutes == 0


@pytest.mark.parametrize("mutation", ["symbol", "timeframe", "off_grid", "overlap", "same_legs"])
def test_quality_rejects_malformed_identity_and_grid(make_bars, windows, mutation):
    spot, ce, pe = (make_bars(name) for name in ("SPOT", "CE", "PE"))
    if mutation == "symbol":
        ce[0] = replace(ce[0], symbol="ROLLING_ATM")
    elif mutation == "timeframe":
        spot[0] = replace(spot[0], timeframe=Timeframe.M5)
    elif mutation == "off_grid":
        pe[0] = replace(pe[0], timestamp=pe[0].timestamp + timedelta(seconds=1))
    elif mutation == "overlap":
        windows = [windows[0], windows[0]]
    with pytest.raises(DataError):
        if mutation == "same_legs":
            build_quality_report(
                spot, ce, ce, windows=windows, spot_symbol="SPOT", ce_symbol="CE", pe_symbol="CE"
            )
        else:
            report(spot, ce, pe, windows)


def test_report_writer_preserves_decimal_and_iso_timestamps(tmp_path, windows):
    start, end = windows[0].start, windows[0].end
    full = SeriesQuality(10, 0, 0, 0, 0, start, end)
    empty = SeriesQuality(0, 10, 0, 0, 0, None, None)
    metrics = QualityReport(10, full, empty, full, 0, 10, Decimal("0"), None, None, 0)
    path = tmp_path / "quality.json"
    write_quality_report(path, metrics)
    actual = read_json(path)
    assert actual["complete_ratio"] == "0"
    assert actual["spot"]["first_label"] == start.isoformat()
    assert actual["spot"]["last_close"] == end.isoformat()
    assert actual["ce"]["first_label"] is None and actual["last_complete"] is None
