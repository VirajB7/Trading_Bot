"""Load explicitly sourced historical metadata; never substitute current defaults."""

from __future__ import annotations

import csv
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

from data.storage import DataError, read_json
from models import OptionContract, OptionType


@dataclass(frozen=True)
class ContractRecord:
    """A sourced specification valid on [effective_date, valid_until).

    An omitted upper bound means through contract expiry, never beyond it.
    Source should identify a dated exchange circular/archive, not a current
    symbol master presented as historical evidence.
    """

    contract: OptionContract
    valid_until: date | None
    source: str

    def __post_init__(self) -> None:
        if not self.source.strip():
            raise DataError("Historical metadata needs provenance")
        if self.valid_until is not None and self.valid_until <= self.contract.effective_date:
            raise DataError("Metadata validity window must be positive")


def load_contracts(path: Path) -> tuple[ContractRecord, ...]:
    """Read CSV; preserve exact prices and all versions for historical lookup.

    Required columns: contract_id, underlying, expiry, strike, option_type,
    lot_size, tick_size, effective_date, valid_until, source. Empty valid_until
    is permitted. No lot size, tick size, expiry, or source is inferred.
    """
    required = {
        "contract_id",
        "underlying",
        "expiry",
        "strike",
        "option_type",
        "lot_size",
        "tick_size",
        "effective_date",
        "valid_until",
        "source",
    }
    try:
        with path.open(newline="", encoding="utf-8") as stream:
            reader = csv.DictReader(stream)
            if reader.fieldnames is None or set(reader.fieldnames) != required:
                raise DataError("Invalid historical metadata columns")
            records = []
            for row in reader:
                if None in row or any(value is None for value in row.values()):
                    raise DataError("Invalid historical metadata row")
                contract = OptionContract(
                    contract_id=row["contract_id"],
                    underlying=row["underlying"],
                    expiry=date.fromisoformat(row["expiry"]),
                    strike=Decimal(row["strike"]),
                    option_type=OptionType(row["option_type"]),
                    lot_size=int(row["lot_size"]),
                    tick_size=Decimal(row["tick_size"]),
                    effective_date=date.fromisoformat(row["effective_date"]),
                )
                records.append(
                    ContractRecord(
                        contract=contract,
                        valid_until=date.fromisoformat(row["valid_until"])
                        if row["valid_until"]
                        else None,
                        source=row["source"],
                    )
                )
            return tuple(records)
    except (OSError, ValueError, TypeError, ArithmeticError):
        raise DataError("Unable to load valid sourced contract metadata") from None


def lookup_contract(
    records: Sequence[ContractRecord], contract_id: str, on: date
) -> OptionContract:
    """Return exactly one applicable version; missing/ambiguous data raises DataError.

    No latest-record fallback across gaps or future effective dates. Overlapping
    versions (including duplicates) are ambiguous. Versions of an ID must agree
    on identity: underlying, strike, expiry, and option type.
    """
    versions = [record for record in records if record.contract.contract_id == contract_id]

    identities = set()
    applicable: list[OptionContract] = []

    for record in versions:
        contract = record.contract
        identities.add(
            (
                contract.underlying,
                contract.strike,
                contract.expiry,
                contract.option_type,
            )
        )

        if on < contract.effective_date or on > contract.expiry:
            continue
        if record.valid_until is not None and on >= record.valid_until:
            continue
        applicable.append(contract)

    if len(identities) > 1:
        raise DataError("Records disagree on contract identity")
    if len(applicable) != 1:
        raise DataError(f"Expected exactly one applicable version, found {len(applicable)}")

    return applicable[0]


@dataclass(frozen=True)
class TradingCalendar:
    """Explicit exchange dates within a known inclusive coverage interval.

    Holidays are represented by absence, not weekday guesses. Expiries are
    supplied explicitly, including exchange-rescheduled dates.
    """

    covered_from: date
    covered_through: date
    sessions: tuple[date, ...]
    expiries: tuple[date, ...]
    source: str

    def __post_init__(self) -> None:
        if self.covered_from > self.covered_through or not self.source.strip():
            raise DataError("Calendar needs coverage and provenance")
        for values in (self.sessions, self.expiries):
            if values != tuple(sorted(set(values))):
                raise DataError("Calendar dates must be unique and sorted")
            if any(not self.covered_from <= day <= self.covered_through for day in values):
                raise DataError("Calendar date outside declared coverage")
        if not set(self.expiries) <= set(self.sessions):
            raise DataError("Expiry must be a listed trading session")


def load_calendar(path: Path) -> TradingCalendar:
    """Load sourced JSON: coverage endpoints, sessions, expiries, and source."""
    raw = read_json(path)
    try:
        return TradingCalendar(
            covered_from=date.fromisoformat(raw["covered_from"]),
            covered_through=date.fromisoformat(raw["covered_through"]),
            sessions=tuple(date.fromisoformat(day) for day in raw["sessions"]),
            expiries=tuple(date.fromisoformat(day) for day in raw["expiries"]),
            source=raw["source"],
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        raise DataError("Unable to load valid sourced trading calendar") from None


def sessions_between(calendar: TradingCalendar, start: date, end: date) -> tuple[date, ...]:
    """Return explicit sessions in (start, end], for T6 expiry-session counting.

    Reject reversed bounds or either endpoint outside known calendar coverage.
    A holiday/weekend start is valid inside coverage. Same-day bounds yield ().
    """
    if start > end:
        raise DataError("Session range start is after its end")
    if start < calendar.covered_from or end > calendar.covered_through:
        raise DataError("Session range is outside calendar coverage")
    return tuple(session for session in calendar.sessions if start < session <= end)
