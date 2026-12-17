"""Offline tests using explicitly synthetic, credential-free protocol fixtures."""

from __future__ import annotations

import copy
import io
import json
import ssl
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock
from urllib.error import HTTPError, URLError

import pytest

from data.fyers_sample import (
    BASE,
    FyersClient,
    FyersHTTPError,
    _data_path,
    _NoRedirect,
    _tls_context,
    collect_sample,
    main,
    sanitize_response,
    select_pair,
)
from data.sample_bars import (
    SampleError,
    decimal,
    integer,
    map_candles,
    synchronize_minutes,
    timestamp_evidence,
)
from models import IST, Timeframe


@pytest.fixture
def fixture():
    path = Path(__file__).parent / "fixtures" / "synthetic_sample.json"
    return json.loads(path.read_text(), parse_float=Decimal)


def bars(fixture, key):
    response = fixture["responses"][key]
    frame = Timeframe.M1 if key.endswith("1m") else Timeframe.M5
    return map_candles(response, response["symbol"], frame)


class FakeClient:
    def __init__(self, fixture):
        self.responses = fixture["responses"]
        self.calls = []
        self.expired_requests = 0

    def get(self, operation, parameters):
        self.calls.append((operation, parameters.copy()))
        if operation in ("expiries", "contracts"):
            return copy.deepcopy(self.responses[operation])
        prefix = (
            "spot"
            if operation == "history"
            else ("ce" if parameters["symbol"].endswith("CE") else "pe")
        )
        self.expired_requests += operation == "expired_history"
        return copy.deepcopy(self.responses[prefix + "_" + parameters["resolution"] + "m"])


def collect(client):
    return collect_sample(
        client,
        sample_date=date(2026, 11, 25),
        expiry=date(2026, 12, 1),
        minutes=10,
    )


def test_mapping_preserves_decimal_epoch_ist_and_optional_oi(fixture):
    response = fixture["responses"]["ce_1m"]
    response["candles"][0][1] = Decimal("100.1234567890123456789")
    result = bars(fixture, "ce_1m")
    assert result[0].open == Decimal("100.1234567890123456789")
    assert result[0].timestamp == datetime(2026, 11, 25, 9, 15, tzinfo=IST)
    assert result[0].timestamp.tzinfo is IST
    assert result[0].close_time == datetime(2026, 11, 25, 9, 16, tzinfo=IST)
    assert result[0].open_interest == 5000
    assert bars(fixture, "spot_1m")[0].open_interest is None
    assert bars(fixture, "spot_5m")[0].close_time.minute == 20


def test_mapping_sorts_and_collapses_identical_duplicates(fixture):
    response = fixture["responses"]["ce_1m"]
    response["candles"].append(response["candles"][0][:])
    response["candles"].reverse()
    result = bars(fixture, "ce_1m")
    assert len(result) == 10
    assert result[0].timestamp.minute == 15


def test_conflicting_duplicates_fail(fixture):
    response = fixture["responses"]["ce_1m"]
    row = response["candles"][0][:]
    row[1] += 1
    response["candles"].append(row)
    with pytest.raises(SampleError, match="Conflicting"):
        bars(fixture, "ce_1m")


@pytest.mark.parametrize(
    "index,value",
    [
        (0, True),
        (0, 1),
        (1, "NaN"),
        (1, "Infinity"),
        (1, -1),
        (2, 1),
        (3, 1000),
        (4, None),
        (5, -1),
        (5, "1.5"),
        (6, -1),
    ],
)
def test_malformed_rows_fail(fixture, index, value):
    fixture["responses"]["ce_1m"]["candles"][0][index] = value
    with pytest.raises(SampleError):
        bars(fixture, "ce_1m")


def test_named_optional_columns_and_null_oi(fixture):
    response = fixture["responses"]["ce_1m"]
    response["columns"] = response["columns"][:6] + ["iv", "open_interest"]
    for row in response["candles"]:
        row[6:] = [None, None]
    assert bars(fixture, "ce_1m")[0].open_interest is None
    response["candles"][0][-1] = 123
    assert bars(fixture, "ce_1m")[0].open_interest == 123


@pytest.mark.parametrize("mutation", ["symbol", "resolution", "columns", "row_length"])
def test_schema_mismatch_fails(fixture, mutation):
    response = fixture["responses"]["ce_1m"]
    symbol = response["symbol"]
    if mutation == "row_length":
        response["candles"][0].pop()
    else:
        response[mutation] = {"symbol": "WRONG", "resolution": "5", "columns": []}[mutation]
    with pytest.raises(SampleError):
        map_candles(response, symbol, Timeframe.M1)


def test_empty_and_legacy_core_response():
    assert map_candles({"s": "no_data", "candles": []}, "X", Timeframe.M1) == []
    assert map_candles({"s": "ok", "candles": []}, "X", Timeframe.M1) == []
    with pytest.raises(SampleError):
        map_candles({"s": "error", "message": "secret"}, "X", Timeframe.M1)


def test_missing_leg_and_wholly_missing_minutes_remain_none(fixture):
    one = [bars(fixture, name + "_1m") for name in ("spot", "ce", "pe")]
    start = one[0][0].timestamp
    one[1].pop(1)
    for series in one:
        series[:] = [bar for bar in series if bar.timestamp != start + timedelta(minutes=3)]
    result = synchronize_minutes(*one, start=start, end=start + timedelta(minutes=10))
    assert len(result) == 10
    assert result[1].ce is None
    assert result[1].spot is not None and result[1].pe is not None
    assert not result[1].has_both_legs
    assert (result[3].spot, result[3].ce, result[3].pe) == (None, None, None)
    assert result[2].is_complete


def test_sync_rejects_wrong_interval(fixture):
    first = bars(fixture, "spot_5m")
    with pytest.raises(SampleError, match="one-minute"):
        synchronize_minutes(first, [], [], start=first[0].timestamp, end=first[0].close_time)


def test_open_label_evidence_uses_real_group_values_and_detects_mismatch(fixture):
    one, five = bars(fixture, "ce_1m"), bars(fixture, "ce_5m")
    assert (five[0].open, five[0].high, five[0].low, five[0].close, five[0].volume) == (
        Decimal("100"),
        Decimal("107"),
        Decimal("98"),
        Decimal("105"),
        510,
    )
    evidence = timestamp_evidence(one, five)
    assert evidence["convention"] == "bar_open_supported"
    assert evidence["matching_complete_5m_groups"] == 2
    fixture["responses"]["ce_5m"]["candles"][0][4] = 104
    assert timestamp_evidence(one, bars(fixture, "ce_5m"))["convention"] == "unverified"


def test_incomplete_or_shifted_timestamp_evidence_is_not_verified(fixture):
    one, five = bars(fixture, "ce_1m"), bars(fixture, "ce_5m")
    assert timestamp_evidence(one[1:], five)["convention"] == "unverified"
    assert timestamp_evidence([], [])["convention"] == "unverified"
    for row in fixture["responses"]["ce_5m"]["candles"]:
        row[0] += 300
    assert timestamp_evidence(one, bars(fixture, "ce_5m"))["convention"] == "unverified"


def test_atm_tie_selects_lower_same_expiry_pair(fixture):
    symbols = fixture["responses"]["contracts"]["data"]["contracts"]["options"]
    ce, pe, strike = select_pair(symbols, Decimal("26025"))
    assert strike == Decimal("26000")
    assert ce == "NSE:NIFTY26D0126000CE" and pe == "NSE:NIFTY26D0126000PE"
    assert select_pair(symbols, Decimal("26026"))[2] == Decimal("26050")
    with pytest.raises(SampleError):
        select_pair([symbols[0]], Decimal("26000"))


@pytest.mark.parametrize("value", [True, None, "NaN", "Infinity", "1.1"])
def test_invalid_integer_fields(value):
    with pytest.raises(SampleError):
        integer(value)


def test_sanitizer_excludes_credentials_messages_and_unrelated_data():
    payload = {
        "s": "ok",
        "access_token": "SECRET",
        "message": "SECRET",
        "data": {
            "account_id": "SECRET",
            "token": "SECRET",
            "expiry_date": "2026-12-01",
            "contracts": {"options": ["NSE:NIFTY26D0126000CE"], "password": "SECRET"},
        },
    }
    encoded = json.dumps(sanitize_response(payload))
    assert "SECRET" not in encoded
    assert "NSE:NIFTY26D0126000CE" in encoded


def test_client_missing_auth_and_no_credentials_in_repr():
    with pytest.raises(SampleError, match="Set FYERS"):
        FyersClient("", "")
    client = FyersClient("app-100", "SECRET")
    assert "SECRET" not in repr(client)


def test_client_uses_read_only_endpoint_and_decimal_json():
    client = FyersClient("app-100", "SECRET")
    response = Mock()
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    response.read.return_value = b'{"s":"ok","candles":[[1,100.1234567890123456789]]}'
    client._opener = Mock()
    client._opener.open.return_value = response
    result = client.get("history", {"symbol": "NSE:NIFTY50-INDEX"})
    assert result["candles"][0][1] == Decimal("100.1234567890123456789")
    request = client._opener.open.call_args.args[0]
    assert request.full_url.startswith(BASE + "/history?")
    assert request.get_method() == "GET"
    assert request.get_header("Authorization") == "app-100:SECRET"
    # FYERS' edge rejects urllib's default signature before checking credentials.
    assert request.get_header("User-agent") == "nifty-straddle-bot/0.1"
    with pytest.raises(SampleError, match="Unsupported"):
        client.get("place_order", {})


@pytest.mark.parametrize(
    "error",
    [
        HTTPError(BASE, 401, "SECRET", {}, io.BytesIO(b"SECRET")),
        HTTPError(BASE, 403, "SECRET", {}, io.BytesIO(b"SECRET")),
        HTTPError(BASE, 429, "SECRET", {}, io.BytesIO(b"SECRET")),
        URLError("SECRET"),
        TimeoutError("SECRET"),
    ],
)
def test_connection_errors_are_sanitized_and_not_retried(error):
    client = FyersClient("app-100", "SECRET")
    client._opener = Mock()
    client._opener.open.side_effect = error
    with pytest.raises(SampleError) as caught:
        client.get("history", {})
    assert "SECRET" not in str(caught.value)
    assert client._opener.open.call_count == 1


def test_no_redirect_can_forward_auth():
    assert _NoRedirect().redirect_request(None, None, 302, "", {}, "https://other") is None


def test_request_budget_prevents_network_call():
    client = FyersClient("app-100", "SECRET", expired_budget=0)
    client._opener = Mock()
    with pytest.raises(SampleError, match="budget exhausted"):
        client.get("expired_history", {})
    client._opener.open.assert_not_called()


def test_client_paces_requests_below_standard_limits(monkeypatch):
    now = [100.0]
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        now[0] += seconds

    monkeypatch.setattr("data.fyers_sample.monotonic", lambda: now[0])
    monkeypatch.setattr("data.fyers_sample.sleep", sleep)
    response = Mock()
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    response.read.return_value = b'{"s":"ok","candles":[]}'
    client = FyersClient("app-100", "SECRET")
    client._opener = Mock()
    client._opener.open.return_value = response
    client.get("history", {})
    client.get("history", {})
    client.get("history", {})
    assert waits == [1.25, 1.25]


def test_rate_limit_diagnostics_and_latched_stop():
    client = FyersClient("app-100", "SECRET")
    client._opener = Mock()
    client._opener.open.side_effect = HTTPError(
        BASE,
        429,
        "SECRET",
        {"Retry-After": "60"},
        io.BytesIO(b'{"s":"error","code":-429,"message":"SECRET"}'),
    )
    with pytest.raises(FyersHTTPError) as caught:
        client.get("history", {})
    assert caught.value.operation == "history"
    assert caught.value.provider_code == -429
    assert caught.value.retry_after_seconds == 60
    assert "SECRET" not in str(caught.value)
    with pytest.raises(SampleError, match="no further requests"):
        client.get("expired_history", {})
    assert client._opener.open.call_count == 1
    assert client.expired_requests == 0


def test_sample_round_trip_uses_fixed_pair_and_reports_only_sample_overlap(fixture):
    client = FakeClient(fixture)
    sample = collect(client)
    report = sample["report"]
    assert report["status"] == "verified_sample"
    assert report["expired_history_requests_this_run"] == 4
    assert report["coverage"]["complete_minutes"] == 10
    assert report["coverage"]["first_complete_minute"] == "2026-11-25T09:15:00+05:30"
    assert "full lookback limits are not verified" in report["coverage"]["scope"]
    assert report["metadata"]["observed_fields"] == {"expiry_date": "2026-12-01"}
    assert report["metadata"]["historical_lot_size"].startswith("unverified")
    option_calls = [p for op, p in client.calls if op == "expired_history"]
    assert {p["symbol"] for p in option_calls} == {report["ce_symbol"], report["pe_symbol"]}
    assert all(p["include_greeks"] == "0" for p in option_calls)
    assert sample["synchronized_minutes"][0]["ce"]["open"] == "100"
    assert len(client.calls) == 8


def test_sample_gap_stays_explicit_and_mismatch_is_inconclusive(fixture):
    fixture["responses"]["pe_1m"]["candles"].pop(2)
    sample = collect(FakeClient(fixture))
    assert sample["report"]["status"] == "inconclusive"
    assert sample["synchronized_minutes"][2]["pe"] is None
    assert sample["report"]["coverage"]["complete_minutes"] == 9


def test_invalid_dates_and_discovery_fail_before_expired_requests(fixture):
    client = FakeClient(fixture)
    with pytest.raises(SampleError, match="sample_date"):
        collect_sample(client, sample_date=date(2026, 12, 1), expiry=date(2026, 12, 1))
    assert not client.calls
    fixture["responses"]["expiries"]["data"]["expiry_dates"]["options"] = []
    with pytest.raises(SampleError, match="expiry absent"):
        collect(client)
    assert client.expired_requests == 0


def test_cli_without_credentials_creates_no_output(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("FYERS_CLIENT_ID", raising=False)
    monkeypatch.delenv("FYERS_ACCESS_TOKEN", raising=False)
    output = tmp_path / "no_output.json"
    monkeypatch.setattr("data.fyers_sample._data_path", lambda _: output)
    assert (
        main(
            [
                "--sample-date",
                "2026-11-25",
                "--expiry-date",
                "2026-12-01",
                "--output",
                "unused",
            ]
        )
        == 2
    )
    assert not output.exists()
    assert "Set FYERS_CLIENT_ID" in capsys.readouterr().err


def test_cli_output_scope():
    import argparse

    with pytest.raises(argparse.ArgumentTypeError):
        _data_path("models.py")


def test_money_parser_rejects_nonnumeric():
    with pytest.raises(SampleError):
        decimal("not a number")


@pytest.mark.parametrize(
    "payload",
    [
        b'{"s":"error","code":-429,"message":"SECRET"}',
        b'{"s":"error","code":-16,"message":"SECRET"}',
        b'{"s":"error","code":-403,"message":"SECRET"}',
        b'{"s":"ok",',
        b"[]",
    ],
)
def test_client_rejected_or_malformed_body_is_safe(payload):
    client = FyersClient("app-100", "SECRET")
    response = Mock()
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    response.read.return_value = payload
    client._opener = Mock()
    client._opener.open.return_value = response
    with pytest.raises(SampleError) as caught:
        client.get("expired_history", {})
    assert "SECRET" not in str(caught.value)
    assert client.expired_requests == 1
    assert client._opener.open.call_count == 1


def test_cli_success_serializes_models_with_no_secret_fields(
    fixture, monkeypatch, tmp_path, capsys
):
    client = FakeClient(fixture)
    monkeypatch.setenv("FYERS_CLIENT_ID", "TEST_APP_ID")
    monkeypatch.setenv("FYERS_ACCESS_TOKEN", "TEST_SECRET")
    monkeypatch.setattr("data.fyers_sample.FyersClient", lambda *a, **kw: client)
    output = tmp_path / "sample.json"
    monkeypatch.setattr("data.fyers_sample._data_path", lambda _: output)
    assert (
        main(
            [
                "--sample-date",
                "2026-11-25",
                "--expiry-date",
                "2026-12-01",
                "--minutes",
                "10",
            ]
        )
        == 0
    )
    text = output.read_text()
    assert "TEST_SECRET" not in text and "TEST_APP_ID" not in text
    assert json.loads(text)["synchronized_minutes"][0]["ce"]["open"] == "100"
    assert "TEST_SECRET" not in capsys.readouterr().out


def test_fixture_provenance_cannot_be_mistaken_for_actual_download(fixture):
    assert fixture["provenance"] == "synthetic_protocol_fixture_NOT_actual_FYERS_output"


def test_sync_rejects_mixed_fixed_contract_series(fixture):
    from dataclasses import replace

    one = bars(fixture, "ce_1m")
    one[-1] = replace(one[-1], symbol="NSE:NIFTY26D0126050CE")
    with pytest.raises(SampleError, match="Mixed symbols"):
        synchronize_minutes(
            [],
            one,
            [],
            start=one[0].timestamp,
            end=one[-1].close_time,
        )


def test_ambiguous_expiry_encoding_cannot_form_one_pair(fixture):
    symbols = fixture["responses"]["contracts"]["data"]["contracts"]["options"]
    symbols += ["NSE:NIFTY26DEC26000CE", "NSE:NIFTY26DEC26000PE"]
    with pytest.raises(SampleError, match="Ambiguous expiry"):
        select_pair(symbols, Decimal("26000"))


@pytest.mark.parametrize("custom", [None, "SSL_CERT_FILE", "SSL_CERT_DIR"])
def test_macos_missing_ca_fallback_respects_custom_trust(monkeypatch, custom):
    ctx = Mock()
    ctx.cert_store_stats.return_value = {"x509_ca": 0}
    monkeypatch.setattr("data.fyers_sample.sys.platform", "darwin")
    monkeypatch.setattr(ssl, "create_default_context", lambda: ctx)
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: Mock(cafile=None, capath=None))
    monkeypatch.setattr(Path, "is_file", lambda path: str(path) == "/etc/ssl/cert.pem")
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    if custom:
        monkeypatch.setenv(custom, "/custom")
    assert _tls_context() is ctx
    if custom:
        ctx.load_verify_locations.assert_not_called()
    else:
        ctx.load_verify_locations.assert_called_once_with(cafile="/etc/ssl/cert.pem")


def test_tls_failure_is_specific_and_sanitized():
    client = FyersClient("app-100", "SECRET", expired_budget=0)
    client._opener = Mock()
    client._opener.open.side_effect = URLError(ssl.SSLCertVerificationError("SECRET"))
    with pytest.raises(SampleError, match="TLS certificate verification") as caught:
        client.get("history", {})
    assert "SECRET" not in str(caught.value)
    assert client._opener.open.call_count == 1
