"""T4 disk/JSON plumbing. Prices are serialized as exact decimal strings."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from models import Candle, Timeframe


class DataError(ValueError):
    """Data/cache validation error suitable for local diagnostics."""


def read_json(path: Path) -> Any:
    """Read JSON without converting decimal numbers through binary floats."""
    try:
        return json.loads(path.read_text(encoding="utf-8"), parse_float=Decimal)
    except (OSError, ValueError, UnicodeError):
        raise DataError("Unable to read valid data JSON") from None


def _encode(value: object) -> str:
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise DataError("Non-finite decimal in output")
        return str(value)
    raise TypeError("Unsupported data JSON value")


def write_json(path: Path, value: object) -> None:
    """Atomically replace a JSON file, fsyncing before rename; no partial writes."""
    encoded = json.dumps(value, default=_encode, allow_nan=False, indent=2) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@contextmanager
def exclusive_lock(path: Path) -> Iterator[None]:
    """Serialize cooperating local downloaders on macOS/Linux using flock.

    Use one shared cache root for every process on an account. This lock cannot
    observe requests made by other machines, applications, or the T3 sample CLI.
    """
    import fcntl

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def candle_record(bar: Candle) -> dict[str, Any]:
    """Create the normalized, credential-free disk representation."""
    return {
        "symbol": bar.symbol,
        "timeframe": bar.timeframe.value,
        "timestamp": bar.timestamp.isoformat(),
        "open": str(bar.open),
        "high": str(bar.high),
        "low": str(bar.low),
        "close": str(bar.close),
        "volume": bar.volume,
        "open_interest": bar.open_interest,
    }


def candle_from_record(record: dict[str, Any]) -> Candle:
    """Restore a normalized candle through shared model validation."""
    try:
        if type(record["volume"]) is not int or (
            record["open_interest"] is not None and type(record["open_interest"]) is not int
        ):
            raise DataError("Non-integral candle counts")
        return Candle(
            symbol=record["symbol"],
            timeframe=Timeframe(record["timeframe"]),
            timestamp=datetime.fromisoformat(record["timestamp"]),
            **{name: Decimal(record[name]) for name in ("open", "high", "low", "close")},
            volume=record["volume"],
            open_interest=record["open_interest"],
        )
    except (KeyError, TypeError, ValueError, ArithmeticError):
        raise DataError("Invalid normalized candle record") from None
