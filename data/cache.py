"""Resumable historical downloads with a persistent expired-history quota.

No network work runs on import. Inject the T3 read-only FyersClient or an offline
fake. All cooperating clients for an account must share the same cache root.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Protocol

from data.fyers_sample import sanitize_response
from data.sample_bars import map_candles
from data.storage import (
    DataError,
    candle_from_record,
    candle_record,
    exclusive_lock,
    read_json,
    write_json,
)
from models import IST, Candle, Timeframe, ensure_ist

LOGGER = logging.getLogger(__name__)
EXPIRED_DAILY_LIMIT = 10


class QuotaExceeded(DataError):
    """No expired-history allowance remains; do not issue a request."""


class HistoryAPI(Protocol):
    """Transport seam implemented by FyersClient and offline test doubles."""

    def get(self, operation: str, parameters: Mapping[str, str]) -> dict[str, Any]:
        """Fetch a single read-only response; never retry automatically."""
        ...


@dataclass(frozen=True)
class DownloadRequest:
    """One fixed instrument/range, with inclusive start and exclusive end.

    Caller supplies verified symbols and chunks within provider coverage/range
    limits; this module does not invent contracts or assume full lookback access.
    """

    symbol: str
    start: datetime
    end: datetime
    expired: bool
    timeframe: Timeframe = Timeframe.M1

    def __post_init__(self) -> None:
        if not self.symbol.strip() or type(self.expired) is not bool:
            raise DataError("Require symbol and explicit expired flag")
        start, end = ensure_ist(self.start), ensure_ist(self.end)
        if start >= end or any(t.second or t.microsecond for t in (start, end)):
            raise DataError("Require positive minute-aligned range")
        object.__setattr__(self, "start", start)
        object.__setattr__(self, "end", end)

    def record(self) -> dict[str, Any]:
        """Canonical cache identity, independent of credentials and wall clock."""
        return {
            "symbol": self.symbol,
            "start": self.start.isoformat(),
            "end_exclusive": self.end.isoformat(),
            "expired": self.expired,
            "timeframe": self.timeframe.value,
        }

    @property
    def key(self) -> str:
        """Filesystem-safe request identity (range and fixed symbol included)."""
        encoded = json.dumps(self.record(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode()).hexdigest()

    def parameters(self) -> dict[str, str]:
        """Encode the already verified T3 endpoint's epoch-range convention."""
        result = {
            "symbol": self.symbol,
            "resolution": str(self.timeframe.minutes),
            "date_format": "0",
            "range_from": str(int(self.start.timestamp())),
            "range_to": str(int(self.end.timestamp()) - 1),
        }
        if self.expired:
            result.update(include_oi="1", include_greeks="0")
        else:
            result.update(cont_flag="0", oi_flag="0")
        return result


@dataclass
class DownloadState:
    """Persisted attempts by IST date and completed request keys.

    Counts include failures and unknown outcomes. Seed known external usage
    before using this scaffold (including the four T3 calls on 2026-12-10).
    Entries for old dates remain intact, including after clock rollback.
    """

    expired_attempts: dict[str, int] = field(default_factory=dict)
    completed: set[str] = field(default_factory=set)


def needs_download(state: DownloadState, request: DownloadRequest, *, cache_valid: bool) -> bool:
    """Return False only for a completed request with a valid disk artifact.

    An interrupted write with an artifact but no checkpoint is deliberately
    retried within quota. Completed-but-absent artifacts raise DataError for
    manual diagnosis, rather than silently spending another request.
    """
    if request.key in state.completed:
        if cache_valid:
            return False
        raise DataError("Checkpoint without artifact")
    return True


def reserve_quota(state: DownloadState, request: DownloadRequest, now: datetime) -> None:
    """Reserve BEFORE I/O, counting every expired attempt, including failures.

    Naive clocks raise ValueError. Active history costs no expired allowance.
    The caller durably writes the updated state before making a network call.
    """
    current_date = ensure_ist(now).date().isoformat()

    if not request.expired:
        return

    attempts = state.expired_attempts.get(current_date, 0)

    if attempts >= EXPIRED_DAILY_LIMIT:
        raise QuotaExceeded(f"Expired history quota exceeded for {current_date}")

    state.expired_attempts[current_date] = attempts + 1


def mark_complete(state: DownloadState, request: DownloadRequest) -> None:
    """Checkpoint a successfully persisted artifact, idempotently; never refund usage."""
    symbol_key = request.key
    state.completed.add(symbol_key)


class CacheStore:
    """Atomic raw+normalized artifacts and independent quota/checkpoint JSON."""

    def __init__(self, root: Path) -> None:
        self.root = root

    @property
    def state_path(self) -> Path:
        return self.root / "state.json"

    def load_state(self) -> DownloadState:
        """Missing state starts empty; corrupt state fails closed, never resets usage."""
        if not self.state_path.exists():
            return DownloadState()
        record = read_json(self.state_path)
        try:
            if record["version"] != 1:
                raise DataError("Unsupported state version")
            usage, done = record["expired_attempts"], record["completed"]
            if not isinstance(usage, dict) or not isinstance(done, list):
                raise DataError("Invalid checkpoint types")
            for day, count in usage.items():
                if date.fromisoformat(day).isoformat() != day:
                    raise DataError("Attempt dates must use canonical ISO dates")
                if type(count) is not int or count < 0:
                    raise DataError("Invalid attempt counter")
            if any(not isinstance(key, str) or len(key) != 64 for key in done):
                raise DataError("Invalid checkpoint key")
            return DownloadState(dict(usage), set(done))
        except (KeyError, TypeError, ValueError):
            raise DataError("Invalid download state; quota cannot be safely inferred") from None

    def save_state(self, state: DownloadState) -> None:
        """Persist state under the caller's exclusive account lock."""
        write_json(
            self.state_path,
            {
                "version": 1,
                "expired_attempts": state.expired_attempts,
                "completed": sorted(state.completed),
            },
        )

    def artifact_path(self, request: DownloadRequest) -> Path:
        return self.root / "artifacts" / (request.key + ".json")

    def save_artifact(
        self, request: DownloadRequest, raw: Mapping[str, Any], bars: list[Candle]
    ) -> None:
        """Store allowlisted source response and normalized candles together."""
        write_json(
            self.artifact_path(request),
            {
                "version": 1,
                "request": request.record(),
                "raw": sanitize_response(raw),
                "normalized": [candle_record(bar) for bar in bars],
            },
        )

    def load_artifact(self, request: DownloadRequest) -> list[Candle] | None:
        """Validate raw/normalized agreement. Corruption is never a cache miss."""
        path = self.artifact_path(request)
        if not path.exists():
            return None
        record = read_json(path)
        try:
            if record["version"] != 1 or record["request"] != request.record():
                raise DataError("Cache identity mismatch")
            bars = [candle_from_record(row) for row in record["normalized"]]
            if bars != map_candles(record["raw"], request.symbol, request.timeframe):
                raise DataError("Raw and normalized cache disagree")
            if any(not request.start <= b.timestamp or b.close_time > request.end for b in bars):
                raise DataError("Cache candles fall outside the requested range")
            return bars
        except (KeyError, TypeError, ValueError, AttributeError):
            raise DataError("Invalid cache artifact; inspect before resuming") from None


class HistoricalDownloader:
    """Fetch one historical chunk under a durable quota and checkpoint ledger.

    Uses the T3 client's request pacing, safe errors, and 429 stop. No retry loop.
    The lock covers reservation, network I/O, artifact write, and checkpoint.
    """

    def __init__(self, api: HistoryAPI, store: CacheStore) -> None:
        self.api, self.store = api, store

    def fetch(self, request: DownloadRequest, *, now: datetime | None = None) -> list[Candle]:
        """Download one caller-grouped range or reuse its validated checkpoint."""
        with exclusive_lock(self.store.root / "account.lock"):
            state = self.store.load_state()
            cached = self.store.load_artifact(request)
            if not needs_download(state, request, cache_valid=cached is not None):
                if cached is None:
                    raise DataError("Checkpoint without artifact")
                return cached
            reserve_quota(state, request, now if now is not None else datetime.now(IST))
            self.store.save_state(state)
            operation = "expired_history" if request.expired else "history"
            LOGGER.info("Fetching historical chunk %s", request.key)
            payload = self.api.get(operation, request.parameters())
            bars = map_candles(payload, request.symbol, request.timeframe)
            if any(not request.start <= b.timestamp or b.close_time > request.end for b in bars):
                raise DataError("Provider returned candles outside requested range")
            self.store.save_artifact(request, payload, bars)
            mark_complete(state, request)
            self.store.save_state(state)
            return bars
