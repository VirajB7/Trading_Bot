"""Offline quota/checkpoint specifications and independently testable disk/API plumbing."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import Mock

import pytest

from data.cache import (
    CacheStore,
    DownloadRequest,
    DownloadState,
    HistoricalDownloader,
    QuotaExceeded,
    mark_complete,
    needs_download,
    reserve_quota,
)
from data.fyers_sample import FyersHTTPError
from data.storage import DataError, candle_from_record, candle_record, read_json, write_json
from models import IST


@pytest.fixture
def request_chunk(start):
    return DownloadRequest("CE", start, start + timedelta(minutes=10), True)


@pytest.fixture
def store(tmp_path):
    return CacheStore(tmp_path / "cache")


def raw_response(bars):
    return {
        "s": "ok",
        "candles": [
            [
                int(b.timestamp.timestamp()),
                str(b.open),
                str(b.high),
                str(b.low),
                str(b.close),
                b.volume,
            ]
            for b in bars
        ],
    }


@pytest.mark.parametrize("already_used", [0, 8, 9])
def test_reservation_counts_attempt_before_io(request_chunk, already_used):
    state = DownloadState({"2026-12-10": already_used})
    now = datetime(2026, 12, 10, 12, tzinfo=IST)
    reserve_quota(state, request_chunk, now)
    assert state.expired_attempts == {"2026-12-10": already_used + 1}
    assert state.completed == set()


@pytest.mark.parametrize("already_used", [10, 11])
def test_exhausted_quota_cannot_mutate_state(request_chunk, already_used):
    state = DownloadState({"2026-12-10": already_used})
    with pytest.raises(QuotaExceeded):
        reserve_quota(state, request_chunk, datetime(2026, 12, 10, tzinfo=IST))
    assert state.expired_attempts == {"2026-12-10": already_used}


def test_day_rollover_uses_ist_and_preserves_prior_usage(request_chunk):
    state = DownloadState({"2026-12-10": 10})
    # 18:30 UTC is midnight on the NEXT IST date.
    reserve_quota(state, request_chunk, datetime(2026, 12, 10, 18, 30, tzinfo=UTC))
    assert state.expired_attempts == {"2026-12-10": 10, "2026-12-11": 1}
    with pytest.raises(QuotaExceeded):
        reserve_quota(state, request_chunk, datetime(2026, 12, 10, 23, tzinfo=IST))


def test_active_history_does_not_consume_expired_allowance(request_chunk):
    state = DownloadState({"2026-12-10": 10})
    reserve_quota(state, replace(request_chunk, expired=False), datetime(2026, 12, 10, tzinfo=IST))
    assert state.expired_attempts == {"2026-12-10": 10}


def test_naive_quota_clock_is_rejected(request_chunk):
    with pytest.raises(ValueError):
        reserve_quota(DownloadState(), request_chunk, datetime(2026, 12, 10))


@pytest.mark.parametrize(
    "completed,cache_valid,expected",
    [
        (False, False, True),
        (False, True, True),
        (True, True, False),
    ],
)
def test_resume_decision(request_chunk, completed, cache_valid, expected):
    state = DownloadState(completed={request_chunk.key} if completed else set())
    assert needs_download(state, request_chunk, cache_valid=cache_valid) is expected


def test_checkpoint_without_artifact_fails_closed(request_chunk):
    state = DownloadState(completed={request_chunk.key})
    with pytest.raises(DataError):
        needs_download(state, request_chunk, cache_valid=False)


def test_completion_is_idempotent_and_never_refunds(request_chunk):
    state = DownloadState({"2026-12-10": 3}, {"a" * 64})
    mark_complete(state, request_chunk)
    mark_complete(state, request_chunk)
    assert state.completed == {"a" * 64, request_chunk.key}
    assert state.expired_attempts == {"2026-12-10": 3}


def test_request_identity_and_parameters(request_chunk):
    params = request_chunk.parameters()
    assert int(params["range_to"]) == int(request_chunk.end.timestamp()) - 1
    assert params["include_greeks"] == "0" and params["include_oi"] == "1"
    assert len(request_chunk.key) == 64
    assert replace(request_chunk, symbol="OTHER_CE").key != request_chunk.key
    assert (
        replace(request_chunk, end=request_chunk.end + timedelta(minutes=1)).key
        != request_chunk.key
    )
    assert replace(request_chunk, expired=False).key != request_chunk.key
    utc = replace(request_chunk, start=request_chunk.start.astimezone(UTC))
    assert utc.key == request_chunk.key
    assert replace(request_chunk, expired=False).parameters()["cont_flag"] == "0"


@pytest.mark.parametrize("mutation", ["naive", "empty", "reversed", "seconds"])
def test_invalid_request_fails_before_io(request_chunk, mutation):
    changes = {
        "naive": {"start": request_chunk.start.replace(tzinfo=None)},
        "empty": {"symbol": " "},
        "reversed": {"end": request_chunk.start},
        "seconds": {"start": request_chunk.start.replace(second=1)},
    }
    with pytest.raises(ValueError):
        replace(request_chunk, **changes[mutation])


def test_atomic_json_and_normalized_decimal_round_trip(tmp_path, make_bars):
    bar = replace(make_bars()[0], close=Decimal("100.123456789012345678901"))
    path = tmp_path / "nested" / "artifact.json"
    write_json(path, {"bar": candle_record(bar), "price": bar.close})
    loaded = read_json(path)
    assert loaded["price"] == "100.123456789012345678901"
    assert candle_from_record(loaded["bar"]) == bar
    assert [p.name for p in path.parent.iterdir()] == ["artifact.json"]


def test_atomic_replace_failure_preserves_previous_file(tmp_path, monkeypatch):
    path = tmp_path / "old.json"
    write_json(path, {"old": True})
    monkeypatch.setattr("data.storage.os.replace", Mock(side_effect=OSError("disk failure")))
    with pytest.raises(OSError):
        write_json(path, {"new": True})
    assert read_json(path) == {"old": True}
    assert list(tmp_path.iterdir()) == [path]


def test_state_round_trip_and_missing_file(store):
    assert store.load_state() == DownloadState()
    state = DownloadState({"2026-12-10": 10}, {"f" * 64})
    store.save_state(state)
    assert store.load_state() == state


@pytest.mark.parametrize(
    "record",
    [
        [],
        {"version": 9},
        {"version": 1, "expired_attempts": {"2026-12-10": -1}, "completed": []},
        {"version": 1, "expired_attempts": {"2026-12-10": True}, "completed": []},
        {"version": 1, "expired_attempts": {"nonsense": 0}, "completed": []},
        {"version": 1, "expired_attempts": {"20261210": 10}, "completed": []},
        {"version": 1, "expired_attempts": {}, "completed": [123]},
    ],
)
def test_corrupt_state_is_not_reset(store, record):
    write_json(store.state_path, record)
    with pytest.raises(DataError):
        store.load_state()


def test_artifact_retains_raw_and_normalized_but_excludes_secret_fields(
    store,
    request_chunk,
    make_bars,
):
    bars = make_bars("CE")
    raw = {**raw_response(bars), "access_token": "SECRET", "message": "SECRET"}
    assert store.load_artifact(request_chunk) is None
    store.save_artifact(request_chunk, raw, bars)
    assert store.load_artifact(request_chunk) == bars
    text = store.artifact_path(request_chunk).read_text()
    assert "SECRET" not in text
    assert {"raw", "normalized"} <= json.loads(text).keys()


def test_no_data_is_a_valid_empty_artifact(store, request_chunk):
    store.save_artifact(request_chunk, {"s": "no_data", "candles": []}, [])
    assert store.load_artifact(request_chunk) == []


@pytest.mark.parametrize("mutation", ["identity", "normalized", "json"])
def test_corrupt_artifact_is_not_a_silent_cache_miss(store, request_chunk, make_bars, mutation):
    bars = make_bars("CE")
    store.save_artifact(request_chunk, raw_response(bars), bars)
    path = store.artifact_path(request_chunk)
    record = read_json(path)
    if mutation == "json":
        path.write_text("{")
    else:
        if mutation == "identity":
            record["request"]["symbol"] = "WRONG"
        else:
            record["normalized"][0]["close"] = "101.01"
        write_json(path, record)
    with pytest.raises(DataError):
        store.load_artifact(request_chunk)


@pytest.fixture
def wired_decisions(monkeypatch):
    """Isolate I/O tests from unfinished core; no quota/resume solution is supplied."""
    decide, reserve, complete = Mock(return_value=True), Mock(), Mock()
    monkeypatch.setattr("data.cache.needs_download", decide)
    monkeypatch.setattr("data.cache.reserve_quota", reserve)
    monkeypatch.setattr("data.cache.mark_complete", complete)
    return decide, reserve, complete


def test_disk_reservation_precedes_network_and_artifact_precedes_checkpoint(
    store,
    request_chunk,
    make_bars,
    wired_decisions,
):
    _, reserve, complete = wired_decisions
    bars = make_bars("CE")

    def reserve_one(state, request, now):
        state.expired_attempts["2026-12-10"] = 1  # Fixed test setup, not a quota algorithm.

    def network(operation, params):
        assert store.load_state().expired_attempts == {"2026-12-10": 1}
        assert operation == "expired_history" and params == request_chunk.parameters()
        return raw_response(bars)

    reserve.side_effect = reserve_one

    def checkpoint_after_artifact(*_):
        assert store.load_artifact(request_chunk) == bars

    complete.side_effect = checkpoint_after_artifact
    api = Mock(get=Mock(side_effect=network))
    assert HistoricalDownloader(api, store).fetch(request_chunk) == bars
    complete.assert_called_once()
    api.get.assert_called_once()


def test_failed_transport_preserves_reserved_usage_and_never_checkpoints(
    store,
    request_chunk,
    wired_decisions,
):
    _, reserve, complete = wired_decisions
    reserve.side_effect = lambda state, *_: state.expired_attempts.update({"2026-12-10": 1})
    error = FyersHTTPError(429, "expired_history", -429, 60)
    api = Mock(get=Mock(side_effect=error))
    with pytest.raises(FyersHTTPError):
        HistoricalDownloader(api, store).fetch(request_chunk)
    assert store.load_state().expired_attempts == {"2026-12-10": 1}
    assert not store.load_state().completed
    assert store.load_artifact(request_chunk) is None
    complete.assert_not_called()
    api.get.assert_called_once()


def test_cache_hit_never_reserves_or_calls_provider(
    store, request_chunk, make_bars, wired_decisions
):
    decide, reserve, complete = wired_decisions
    bars = make_bars("CE")
    store.save_artifact(request_chunk, raw_response(bars), bars)
    decide.return_value = False
    api = Mock()
    assert HistoricalDownloader(api, store).fetch(request_chunk) == bars
    reserve.assert_not_called()
    complete.assert_not_called()
    api.get.assert_not_called()


def test_quota_rejection_prevents_network_and_artifact(store, request_chunk, wired_decisions):
    _, reserve, _ = wired_decisions
    reserve.side_effect = QuotaExceeded("No allowance")
    api = Mock()
    with pytest.raises(QuotaExceeded):
        HistoricalDownloader(api, store).fetch(request_chunk)
    api.get.assert_not_called()
    assert store.load_artifact(request_chunk) is None


def test_real_resume_across_new_downloader_instances(store, request_chunk, make_bars):
    """Intentionally red until all three quota/checkpoint TODOs are implemented."""
    api = Mock(get=Mock(return_value=raw_response(make_bars("CE"))))
    now = datetime(2026, 12, 10, tzinfo=IST)
    first = HistoricalDownloader(api, store).fetch(request_chunk, now=now)
    second = HistoricalDownloader(api, CacheStore(store.root)).fetch(request_chunk, now=now)
    assert first == second == make_bars("CE")
    api.get.assert_called_once()
    assert store.load_state() == DownloadState({"2026-12-10": 1}, {request_chunk.key})


def test_empty_download_is_checkpointed_and_reused_across_restart(store, request_chunk):
    api = Mock(get=Mock(return_value={"s": "no_data", "candles": []}))
    now = datetime(2026, 12, 10, tzinfo=IST)
    assert HistoricalDownloader(api, store).fetch(request_chunk, now=now) == []
    assert HistoricalDownloader(api, CacheStore(store.root)).fetch(request_chunk, now=now) == []
    api.get.assert_called_once()
    assert store.load_state() == DownloadState({"2026-12-10": 1}, {request_chunk.key})


def test_failed_last_allowance_is_not_refunded_on_restart(store, request_chunk):
    store.save_state(DownloadState({"2026-12-10": 9}))
    api = Mock(get=Mock(side_effect=FyersHTTPError(429, "expired_history", -429, 60)))
    now = datetime(2026, 12, 10, tzinfo=IST)
    with pytest.raises(FyersHTTPError):
        HistoricalDownloader(api, store).fetch(request_chunk, now=now)
    assert store.load_state() == DownloadState({"2026-12-10": 10})
    fresh_api = Mock()
    with pytest.raises(QuotaExceeded):
        HistoricalDownloader(fresh_api, CacheStore(store.root)).fetch(request_chunk, now=now)
    api.get.assert_called_once()
    fresh_api.get.assert_not_called()
