"""FYERS expiry and strike discovery, with sourced NIFTY contract specifications."""

from __future__ import annotations

import csv
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from data.cache import HistoryAPI
from data.fyers_sample import OPTION, SPOT
from data.metadata import ContractRecord, TradingCalendar
from data.storage import DataError, read_json, write_json
from models import IST, OptionContract, OptionType

DAY = timedelta(days=1)
MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]


@dataclass(frozen=True)
class LotRule:
    """Inclusive expiry range. The contract can trade before the range begins."""

    first: date
    last: date
    lot: int
    tick: Decimal
    source: str


DEFAULT_RULES = (
    LotRule(date.min, date(2025, 12, 30), 75, Decimal("0.05"), "NSE/FAOP/70616"),
    LotRule(date(2026, 1, 1), date.max, 65, Decimal("0.05"), "NSE/FAOP/70616"),
)


def load_rules(path: Path | None) -> tuple[LotRule, ...]:
    """Overrides replace the entire table. Never fill gaps with current defaults."""
    if path is None:
        return DEFAULT_RULES
    try:
        if path.suffix.lower() == ".json":
            rows = read_json(path)
        else:
            with path.open(encoding="utf-8", newline="") as stream:
                rows = list(csv.DictReader(stream))
        if not isinstance(rows, list) or not rows:
            raise DataError("Expected a nonempty lot rule table")
        rules = []
        for row in rows:
            lot = str(row["lot_size"])
            tick = Decimal(str(row["tick_size"]))
            rule = LotRule(
                date.fromisoformat(row["expiry_from"]),
                date.fromisoformat(row["expiry_through"]),
                int(lot),
                tick,
                row["source"].strip(),
            )
            if (
                rule.first > rule.last
                or not lot.isdecimal()
                or rule.lot <= 0
                or not tick.is_finite()
                or tick <= 0
                or not rule.source
            ):
                raise DataError("Invalid rule")
            rules.append(rule)
        return tuple(rules)
    except (KeyError, TypeError, AttributeError, ArithmeticError, ValueError, csv.Error):
        raise DataError("Invalid lot rules; supply inclusive expiry ranges and a source") from None


def parse_symbol(symbol: str, expiry: date) -> tuple[Decimal, OptionType]:
    """Validate the broker's weekly date or monthly code against the listed expiry."""
    match = OPTION.fullmatch(symbol) if isinstance(symbol, str) else None
    year = f"{expiry.year % 100:02}"
    weekly = year + "123456789OND"[expiry.month - 1] + f"{expiry.day:02}"
    monthly = year + MONTHS[expiry.month - 1]
    if not match or match["expiry_code"] not in (weekly, monthly):
        raise DataError(f"Unexpected NIFTY option symbol format or expiry mismatch for {expiry}")
    strike = Decimal(match["strike"])
    if strike <= 0:
        raise DataError(f"Invalid NIFTY strike for {expiry}")
    return strike, OptionType(match["right"])


def holidays(path: Path | None) -> set[date]:
    """Read an ISO date array or one ISO date per nonempty line."""
    if path is None:
        return set()
    days = (
        read_json(path)
        if path.suffix.lower() == ".json"
        else [s.strip() for s in path.read_text(encoding="utf-8").splitlines() if s.strip()]
    )
    try:
        if isinstance(days, list):
            return {date.fromisoformat(s) for s in days}
    except (TypeError, ValueError):
        pass
    raise DataError("Expected a list of ISO holiday dates")


def dates(first: date, last: date) -> Iterator[date]:
    for i in range((last - first).days + 1):
        yield first + i * DAY


def _expiry_dates(api: HistoryAPI, beginning: date, through: date) -> tuple[date, ...]:
    """Work backwards so a short final chunk needn't consist only of future dates."""
    expiries = set()
    last = through
    while last >= beginning:
        # FYERS limits expiry lookup to 366 inclusive calendar dates.
        first = max(beginning, last - 365 * DAY)
        payload = api.get(
            "expiries",
            {
                "symbol": SPOT,
                "date_format": "1",
                "range_from": first.isoformat(),
                "range_to": last.isoformat(),
            },
        )
        try:
            values = (
                [] if payload.get("s") == "no_data" else payload["data"]["expiry_dates"]["options"]
            )
            if not isinstance(values, list):
                raise TypeError
            batch = {date.fromisoformat(value) for value in values}
        except (KeyError, TypeError, ValueError):
            raise DataError("Invalid FYERS option expiry list") from None
        if any(not first <= day <= last for day in batch):
            raise DataError("FYERS expiry outside requested dates")
        expiries.update(batch)
        last = first - DAY
    if not expiries:
        raise DataError("No FYERS option expiries found for this period")
    return tuple(sorted(expiries))


def discover_calendar(
    api: HistoryAPI,
    observed: Sequence[date],
    end: date,
    excluded: set[date],
    *,
    snapshot: Path | None = None,
    offline: bool = False,
) -> TradingCalendar:
    """Keep the historical session list empirical, even on a weekday with no data."""
    through = end + 21 * DAY
    if offline:
        if snapshot is None or not snapshot.is_file():
            raise DataError("Missing offline expiry snapshot for this spot range")
        try:
            expiries = tuple(date.fromisoformat(d) for d in read_json(snapshot))
        except (ValueError, TypeError):
            raise DataError("Invalid offline expiry snapshot") from None
        if not expiries:
            raise DataError("Empty offline expiry snapshot")
    else:
        # FYERS rejects future range_to dates on this expired-only endpoint.
        # Keep the full calendar projection separate from broker discovery.
        last_expired = min(through, datetime.now(IST).date() - DAY)
        expiries = _expiry_dates(api, observed[0], last_expired)
    trailing = [d for d in dates(end + DAY, through) if d.weekday() < 5 and d not in excluded]
    calendar = TradingCalendar(
        observed[0],
        through,
        (*observed, *trailing),
        expiries,
        f"FYERS NIFTY M1 observed through {end}; FYERS option expiry-dates; "
        f"later weekdays projected excluding supplied holidays {sorted(map(str, excluded))}",
    )
    if snapshot is not None and not offline:
        write_json(snapshot, list(map(str, expiries)))
    return calendar


def discover_contracts(
    api: HistoryAPI,
    calendar: TradingCalendar,
    start: date,
    rules: Sequence[LotRule],
    directory: Path,
) -> list[ContractRecord]:
    """Checkpoint only validated broker IDs, so interrupted discovery can resume."""
    records = []
    seen = set()
    for expiry in calendar.expiries:
        if expiry < start:
            continue
        matches = [r for r in rules if r.first <= expiry <= r.last]
        if len(matches) != 1:
            raise DataError(f"Expected exactly one sourced lot rule for {expiry}")
        rule = matches[0]
        path = directory / f"{expiry}.json"
        if path.exists():
            symbols = read_json(path)
        else:
            payload = api.get("contracts", {"symbol": SPOT, "expiry_date": str(expiry)})
            try:
                data = payload["data"]
                if data["expiry_date"] != str(expiry):
                    raise DataError(f"FYERS contract expiry mismatch for {expiry}")
                symbols = data["contracts"]["options"]
            except (KeyError, TypeError):
                raise DataError(f"Invalid FYERS contract discovery for {expiry}") from None
        if not isinstance(symbols, list) or not symbols:
            raise DataError(f"No listed NIFTY options for {expiry}")
        # Monthly discovery may repeat identical IDs within the same expiry.
        # Preserve distinct broker strings and reject conflicts across expiries.
        listed = set()
        for symbol in symbols:
            strike, right = parse_symbol(symbol, expiry)
            if symbol in listed:
                continue
            listed.add(symbol)
            if symbol in seen:
                raise DataError(f"Duplicate FYERS option identifier for {expiry}")
            seen.add(symbol)
            contract = OptionContract(
                symbol, "NIFTY", expiry, strike, right, rule.lot, rule.tick, start
            )
            records.append(ContractRecord(contract, None, rule.source))
        if not path.exists():
            write_json(path, symbols)
    return records


def write_contracts(path: Path, records: Sequence[ContractRecord]) -> None:
    """Publish a complete load_contracts CSV via same-directory rename."""
    temporary = path.with_suffix(".csv.tmp")
    with temporary.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(
            (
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
            )
        )
        for record in records:
            c = record.contract
            writer.writerow(
                (
                    c.contract_id,
                    c.underlying,
                    c.expiry,
                    c.strike,
                    c.option_type.value,
                    c.lot_size,
                    c.tick_size,
                    c.effective_date,
                    record.valid_until,
                    record.source,
                )
            )
    temporary.replace(path)
