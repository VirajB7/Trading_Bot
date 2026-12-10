"""No-fill, frozen-symbol, session boundary, and completed-candle acceptance tests."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from data.sample_bars import map_candles
from data.series import SessionWindow, aggregate_spot_five_minutes, synchronize_minutes
from data.storage import DataError
from models import IST, Timeframe


def sync(spot, ce, pe, windows):
    return synchronize_minutes(
        spot,
        ce,
        pe,
        windows=windows,
        spot_symbol="SPOT",
        ce_symbol="CE",
        pe_symbol="PE",
    )


def aggregate(spot, windows, as_of):
    return aggregate_spot_five_minutes(spot, windows=windows, symbol="SPOT", as_of=as_of)


def test_sync_sorts_and_retains_equal_duplicates(make_bars, windows):
    spot, ce, pe = (make_bars(symbol) for symbol in ("SPOT", "CE", "PE"))
    result = sync(spot[::-1] + spot[:1], ce[::-1], pe, windows)
    assert len(result) == 10
    assert [row.timestamp for row in result] == [b.timestamp for b in spot]
    assert all(row.is_complete for row in result)
    assert result[0].ce is ce[0] and result[0].pe is pe[0]


def test_missing_leg_and_wholly_missing_minutes_stay_none(make_bars, windows):
    spot, ce, pe = (make_bars(symbol) for symbol in ("SPOT", "CE", "PE"))
    del ce[2]
    absent = spot[4].timestamp
    spot, ce, pe = ([b for b in series if b.timestamp != absent] for series in (spot, ce, pe))
    rows = sync(spot, ce, pe, windows)
    assert len(rows) == 10
    assert rows[2].ce is None and rows[2].spot is not None and rows[2].pe is not None
    assert (rows[4].spot, rows[4].ce, rows[4].pe) == (None, None, None)
    assert rows[1].is_complete and rows[3].is_complete and rows[5].is_complete


def test_session_windows_never_generate_overnight_bars(make_bars, windows):
    tomorrow = SessionWindow(
        windows[0].start + timedelta(days=1), windows[0].end + timedelta(days=1)
    )
    rows = sync([], [], [], [tomorrow, windows[0]])
    assert len(rows) == 20
    assert rows[9].timestamp == windows[0].end - timedelta(minutes=1)
    assert rows[10].timestamp == tomorrow.start
    assert all(row.spot is None and row.ce is None and row.pe is None for row in rows)
    assert sync([], [], [], []) == []


@pytest.mark.parametrize(
    "mutation",
    [
        "rolling_symbol",
        "timeframe",
        "conflict",
        "off_grid",
        "out_of_window",
        "overlap",
        "same_legs",
    ],
)
def test_sync_rejects_data_that_could_manufacture_a_basket(make_bars, windows, mutation):
    spot, ce, pe = (make_bars(symbol) for symbol in ("SPOT", "CE", "PE"))
    if mutation == "rolling_symbol":
        ce[-1] = replace(ce[-1], symbol="NEW_ATM_CE")
    elif mutation == "timeframe":
        spot[0] = replace(spot[0], timeframe=Timeframe.M5)
    elif mutation == "conflict":
        ce.append(replace(ce[0], close=Decimal("102")))
    elif mutation == "off_grid":
        pe[0] = replace(pe[0], timestamp=pe[0].timestamp + timedelta(seconds=1))
    elif mutation == "out_of_window":
        ce.append(replace(ce[-1], timestamp=windows[0].end))
    elif mutation == "overlap":
        windows = [windows[0], windows[0]]
    with pytest.raises(DataError):
        if mutation == "same_legs":
            synchronize_minutes(
                spot, ce, ce, windows=windows, spot_symbol="SPOT", ce_symbol="CE", pe_symbol="CE"
            )
        else:
            sync(spot, ce, pe, windows)


def test_aggregation_has_exact_decimal_ohlcv_and_open_labels(make_bars, windows):
    result = aggregate(make_bars(), windows, windows[0].end)
    assert len(result.bars) == 2 and result.incomplete_starts == ()
    first = result.bars[0]
    assert first.timeframe is Timeframe.M5
    assert first.timestamp == windows[0].start
    assert first.close_time == windows[0].start + timedelta(minutes=5)
    assert (first.open, first.high, first.low, first.close, first.volume) == (
        Decimal("100"),
        Decimal("107"),
        Decimal("98"),
        Decimal("105"),
        60,
    )
    assert first.open_interest is None


def test_aggregation_waits_for_group_close_and_ignores_future_values(make_bars, windows):
    bars = make_bars()
    cutoff = windows[0].start + timedelta(minutes=5)
    result = aggregate(bars, windows, cutoff)
    assert len(result.bars) == 1 and result.incomplete_starts == ()
    assert aggregate(bars, windows, cutoff - timedelta(microseconds=1)).bars == ()
    changed_future = bars[:5] + [replace(b, high=Decimal("99999")) for b in bars[5:]]
    assert aggregate(changed_future, windows, cutoff) == result


@pytest.mark.parametrize("missing", [[2], list(range(5))])
def test_missing_minutes_omit_entire_closed_group(make_bars, windows, missing):
    bars = [b for i, b in enumerate(make_bars()) if i not in missing]
    result = aggregate(bars, windows, windows[0].end)
    assert len(result.bars) == 1
    assert result.bars[0].timestamp == windows[0].start + timedelta(minutes=5)
    assert result.incomplete_starts == (windows[0].start,)


def test_aggregation_never_bridges_session_or_reports_pending_as_missing(make_bars, windows):
    tomorrow = SessionWindow(
        windows[0].start + timedelta(days=1), windows[0].end + timedelta(days=1)
    )
    bars = make_bars() + [
        replace(b, timestamp=b.timestamp + timedelta(days=1)) for b in make_bars()
    ]
    result = aggregate(bars, [tomorrow, windows[0]], tomorrow.start)
    assert len(result.bars) == 2 and result.incomplete_starts == ()
    assert aggregate([], windows, windows[0].start).incomplete_starts == ()


@pytest.mark.parametrize(
    "mutation", ["symbol", "timeframe", "conflict", "off_grid", "bounds", "naive", "overlap"]
)
def test_aggregation_rejects_invalid_inputs(make_bars, windows, mutation):
    bars, cutoff = make_bars(), windows[0].end
    if mutation == "symbol":
        bars[0] = replace(bars[0], symbol="OPTION")
    elif mutation == "timeframe":
        bars[0] = replace(bars[0], timeframe=Timeframe.M5)
    elif mutation == "conflict":
        bars.append(replace(bars[0], close=Decimal("102")))
    elif mutation == "off_grid":
        bars[0] = replace(bars[0], timestamp=bars[0].timestamp + timedelta(seconds=1))
    elif mutation == "bounds":
        windows = [SessionWindow(windows[0].start + timedelta(minutes=1), windows[0].end)]
    elif mutation == "naive":
        cutoff = cutoff.replace(tzinfo=None)
    else:
        windows = [windows[0], windows[0]]
    with pytest.raises(DataError):
        aggregate(bars, windows, cutoff)


def test_aggregation_collapses_identical_duplicates_and_accepts_unsorted(make_bars, windows):
    bars = make_bars()
    assert aggregate(bars[::-1] + bars[:1], windows, windows[0].end) == aggregate(
        bars, windows, windows[0].end
    )


def test_production_aggregation_matches_actual_t3_broker_bars():
    captured = json.loads(
        (Path(__file__).parent / "fixtures" / "fyers_20261125.json").read_text(),
        parse_float=Decimal,
    )
    symbol = captured["report"]["spot_symbol"]
    raw = captured["responses"]
    one = map_candles(raw["spot_1m"], symbol, Timeframe.M1)
    five = map_candles(raw["spot_5m"], symbol, Timeframe.M5)
    window = SessionWindow(one[0].timestamp, one[-1].close_time)
    result = aggregate_spot_five_minutes(one, windows=[window], symbol=symbol, as_of=window.end)
    assert result.bars == tuple(five)
    assert not result.incomplete_starts


def test_session_window_validation_and_timezone_normalization(windows):
    from datetime import UTC

    window = windows[0]
    assert SessionWindow(window.start.astimezone(UTC), window.end.astimezone(UTC)) == window
    assert window.start.tzinfo is IST
    for start, end in [
        (window.start.replace(tzinfo=None), window.end),
        (window.end, window.start),
        (window.start.replace(hour=8), window.end),
        (window.start, window.end + timedelta(days=1)),
    ]:
        with pytest.raises(ValueError):
            SessionWindow(start, end)
