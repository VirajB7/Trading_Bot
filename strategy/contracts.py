"""Date-effective NIFTY straddle selection (SPEC.md §1)."""

from collections.abc import Sequence
from datetime import date
from decimal import Decimal

from data.metadata import ContractRecord, TradingCalendar, lookup_contract, sessions_between
from data.storage import DataError
from models import OptionType, StraddlePair, require_positive_decimal


def select_expiry(calendar: TradingCalendar, today: date, minimum_sessions: int = 2) -> date:
    """Count exchange sessions in (today, expiry], including rescheduled expiries."""
    if today not in calendar.sessions:
        raise DataError("Signal date is not a listed trading session")
    for expiry in calendar.expiries:
        if expiry > today and len(sessions_between(calendar, today, expiry)) >= minimum_sessions:
            return expiry
    raise DataError("No eligible expiry in calendar coverage")


def select_atm_pair(
    records: Sequence[ContractRecord], today: date, expiry: date, spot: Decimal
) -> StraddlePair:
    """Resolve the nearest listed strike first. Never roll around missing legs."""
    require_positive_decimal(spot, "spot")
    listed = [
        row.contract
        for row in records
        if row.contract.underlying == "NIFTY"
        and row.contract.expiry == expiry
        and row.contract.effective_date <= today <= expiry
        and (row.valid_until is None or today < row.valid_until)
    ]
    if not listed:
        raise DataError("No effective NIFTY contracts for selected expiry")
    strike = min((c.strike for c in listed), key=lambda k: (abs(k - spot), k))
    legs = [c for c in listed if c.strike == strike]
    if len(legs) != 2 or {c.option_type for c in legs} != {OptionType.CE, OptionType.PE}:
        raise DataError("Missing or ambiguous ATM legs")
    by_type = {c.option_type: lookup_contract(records, c.contract_id, today) for c in legs}
    return StraddlePair(by_type[OptionType.CE], by_type[OptionType.PE])
