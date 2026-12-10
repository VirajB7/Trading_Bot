"""Synthetic date-effective metadata and explicit holiday/expiry calendar specs."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from data.metadata import (
    ContractRecord,
    TradingCalendar,
    load_calendar,
    load_contracts,
    lookup_contract,
    sessions_between,
)
from data.storage import DataError, write_json
from models import OptionContract, OptionType


@pytest.fixture
def versions():
    old = OptionContract(
        "SYNTHETIC_CE",
        "NIFTY",
        date(2026, 12, 1),
        Decimal("25750"),
        OptionType.CE,
        50,
        Decimal("0.05"),
        date(2026, 11, 1),
    )
    new = replace(old, lot_size=75, tick_size=Decimal("0.10"), effective_date=date(2026, 11, 25))
    return (
        ContractRecord(old, date(2026, 11, 25), "synthetic dated archive A"),
        ContractRecord(new, None, "synthetic dated archive B"),
    )


@pytest.mark.parametrize(
    "on,index",
    [
        (date(2026, 11, 1), 0),
        (date(2026, 11, 24), 0),
        (date(2026, 11, 25), 1),
        (date(2026, 12, 1), 1),
    ],
)
def test_exact_effective_boundaries_preserve_lot_and_tick(versions, on, index):
    # Reverse source order to rule out positional/latest-record guesses.
    actual = lookup_contract(tuple(reversed(versions)), "SYNTHETIC_CE", on)
    assert actual == versions[index].contract


@pytest.mark.parametrize("on", [date(2026, 10, 31), date(2026, 12, 2)])
def test_metadata_before_listing_or_after_expiry_is_unavailable(versions, on):
    with pytest.raises(DataError):
        lookup_contract(versions, "SYNTHETIC_CE", on)


def test_missing_contract_and_gap_do_not_fall_back(versions):
    with pytest.raises(DataError):
        lookup_contract(versions, "MISSING", date(2026, 11, 25))
    gap = (replace(versions[0], valid_until=date(2026, 11, 20)), versions[1])
    with pytest.raises(DataError):
        lookup_contract(gap, "SYNTHETIC_CE", date(2026, 11, 24))


@pytest.mark.parametrize("mutation", ["overlap", "duplicate", "identity"])
def test_ambiguous_or_inconsistent_contract_records_are_rejected(versions, mutation):
    records = list(versions)
    if mutation == "overlap":
        records[0] = replace(records[0], valid_until=None)
    elif mutation == "duplicate":
        records.append(records[1])
    else:
        records[1] = replace(
            records[1], contract=replace(records[1].contract, strike=Decimal("25800"))
        )
    with pytest.raises(DataError):
        lookup_contract(records, "SYNTHETIC_CE", date(2026, 11, 25))


def test_csv_loader_reads_explicit_exact_values(tmp_path):
    path = tmp_path / "specs.csv"
    path.write_text(
        "contract_id,underlying,expiry,strike,option_type,lot_size,tick_size,"
        "effective_date,valid_until,source\n"
        "SYNTHETIC_CE,NIFTY,2026-12-01,25750,CE,75,0.05,2026-11-01,,synthetic archive\n"
    )
    records = load_contracts(path)
    assert len(records) == 1
    assert records[0].contract.tick_size == Decimal("0.05")
    assert records[0].contract.lot_size == 75
    assert records[0].valid_until is None
    assert records[0].source == "synthetic archive"


@pytest.mark.parametrize("replacement", [",,", ",0,", ",NaN,", ",0.05,"])
def test_missing_or_invalid_tick_never_gets_default(tmp_path, replacement):
    path = tmp_path / "bad.csv"
    # The final case has absent provenance instead of an invalid tick.
    row = "X,NIFTY,2026-12-01,25750,CE,75,0.05,2026-11-01,,source\n"
    if replacement == ",0.05,":
        row = row.replace(",,source", ",,")
    else:
        row = row.replace(",0.05,", replacement)
    path.write_text(
        "contract_id,underlying,expiry,strike,option_type,lot_size,tick_size,"
        "effective_date,valid_until,source\n" + row
    )
    with pytest.raises(DataError):
        load_contracts(path)


@pytest.fixture
def calendar():
    # Synthetic holiday on Monday 23 Nov; expiry moved to Wednesday 25 Nov.
    return TradingCalendar(
        date(2026, 11, 20),
        date(2026, 11, 26),
        (date(2026, 11, 20), date(2026, 11, 24), date(2026, 11, 25), date(2026, 11, 26)),
        (date(2026, 11, 25),),
        "synthetic exchange calendar",
    )


def test_session_count_excludes_today_and_includes_expiry(calendar):
    assert sessions_between(calendar, date(2026, 11, 20), date(2026, 11, 25)) == (
        date(2026, 11, 24),
        date(2026, 11, 25),
    )
    assert sessions_between(calendar, date(2026, 11, 25), date(2026, 11, 25)) == ()
    assert sessions_between(calendar, date(2026, 11, 22), date(2026, 11, 24)) == (
        date(2026, 11, 24),
    )


@pytest.mark.parametrize(
    "start,end",
    [
        (date(2026, 11, 19), date(2026, 11, 25)),
        (date(2026, 11, 20), date(2026, 11, 27)),
        (date(2026, 11, 25), date(2026, 11, 24)),
    ],
)
def test_calendar_never_guesses_outside_verified_coverage(calendar, start, end):
    with pytest.raises(DataError):
        sessions_between(calendar, start, end)


def test_calendar_json_round_trip(tmp_path, calendar):
    path = tmp_path / "calendar.json"
    write_json(
        path,
        {
            "covered_from": calendar.covered_from.isoformat(),
            "covered_through": calendar.covered_through.isoformat(),
            "sessions": [day.isoformat() for day in calendar.sessions],
            "expiries": [day.isoformat() for day in calendar.expiries],
            "source": calendar.source,
        },
    )
    assert load_calendar(path) == calendar


@pytest.mark.parametrize(
    "change",
    [
        {"source": ""},
        {"sessions": (date(2026, 11, 20), date(2026, 11, 20))},
        {"expiries": (date(2026, 11, 23),)},
        {"sessions": (date(2026, 11, 19),)},
    ],
)
def test_invalid_calendar_is_not_silently_repaired(calendar, change):
    with pytest.raises(DataError):
        replace(calendar, **change)
