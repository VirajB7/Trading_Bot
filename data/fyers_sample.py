"""T3-only authenticated FYERS sample CLI. No trading endpoints or bulk cache.

Run ``python -m data.fyers_sample --help``. Credentials are read only from the
environment; responses/errors are allowlisted before anything reaches disk.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import ssl
import sys
from collections.abc import Mapping
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from data.sample_bars import (
    SampleError,
    decimal,
    map_candles,
    synchronize_minutes,
    timestamp_evidence,
)
from models import IST, Candle, Timeframe

SPOT = "NSE:NIFTY50-INDEX"
BASE = "https://api-t1.fyers.in/data"
ENDPOINTS = {
    "history": "/history",
    "expiries": "/history/fno/expired/expiry-dates",
    "contracts": "/history/fno/expired/underlying-symbols",
    "expired_history": "/history/fno/expired/historical-data",
}
OPTION = re.compile(
    r"^NSE:NIFTY(?P<expiry_code>\d{2}(?:[A-Z]{3}|[1-9OND]\d{2}))"
    r"(?P<strike>\d+(?:\.\d+)?)(?P<right>CE|PE)$"
)
METADATA_KEYS = {
    "lot_size",
    "lotSize",
    "tick_size",
    "tickSize",
    "expiry",
    "expiry_date",
    "effective_date",
    "effectiveDate",
    "valid_from",
    "valid_to",
}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Do not forward an Authorization header to any redirected destination.
        return None


class FyersHTTPError(SampleError):
    """Non-secret provider diagnostics; deliberately excludes response messages."""

    def __init__(self, status: int, operation: str, code: int | None, retry_after: int | None):
        self.status = status
        self.operation = operation
        self.provider_code = code
        self.retry_after_seconds = retry_after
        detail = f"FYERS HTTP {status} during {operation}"
        if code is not None:
            detail += f"; provider code {code}"
        if status == 401:
            detail += "; renew FYERS_ACCESS_TOKEN and check FYERS_CLIENT_ID"
        if retry_after is not None:
            detail += f"; Retry-After {retry_after}s"
        super().__init__(detail + "; stopped without retry")


def _tls_context() -> ssl.SSLContext:
    """Use macOS roots when framework Python has no configured CA locations."""
    context = ssl.create_default_context()
    paths = ssl.get_default_verify_paths()
    if (
        sys.platform == "darwin"
        and not paths.cafile
        and not paths.capath
        and "SSL_CERT_FILE" not in os.environ
        and "SSL_CERT_DIR" not in os.environ
        and not context.cert_store_stats()["x509_ca"]
        and Path("/etc/ssl/cert.pem").is_file()
    ):
        context.load_verify_locations(cafile="/etc/ssl/cert.pem")
    return context


class FyersClient:
    """Bounded, read-only REST client using SDK 3.3.0's data endpoint paths."""

    def __init__(self, client_id: str, access_token: str, *, expired_budget: int = 4):
        if not client_id.strip() or not access_token.strip():
            raise SampleError("Set FYERS_CLIENT_ID and FYERS_ACCESS_TOKEN locally")
        if not 0 <= expired_budget <= 10:
            raise SampleError("Expired request budget must be between 0 and 10")
        self._authorization = f"{client_id.strip()}:{access_token.strip()}"
        self._opener = build_opener(_NoRedirect(), HTTPSHandler(context=_tls_context()))
        self._budget = expired_budget
        self.expired_requests = 0
        self._next_request_at = 0.0
        self._rate_limited = False

    def get(self, operation: str, parameters: Mapping) -> dict:
        if operation not in ENDPOINTS:
            raise SampleError("Unsupported sample operation")
        if self._rate_limited:
            raise SampleError("Client stopped after a rate limit; no further requests this run")
        if operation == "expired_history":
            if self.expired_requests >= self._budget:
                raise SampleError("Sample expired-request budget exhausted; no automatic retries")
            self.expired_requests += 1
        wait = self._next_request_at - monotonic()
        if wait > 0:
            sleep(wait)
        # At most 48 requests/minute, below Standard's 5/s and 50/min limits.
        # This is single-run pacing, not T4's persistent account-wide quota cache.
        self._next_request_at = monotonic() + 1.25
        request = Request(
            BASE + ENDPOINTS[operation] + "?" + urlencode(parameters),
            headers={
                "Authorization": self._authorization,
                "version": "3",
                "Accept": "application/json",
                "User-Agent": "nifty-straddle-bot/0.1",
            },
            method="GET",
        )
        try:
            with self._opener.open(request, timeout=30) as response:
                payload = json.loads(response.read(), parse_float=Decimal)
        except HTTPError as exc:
            code = retry_after = None
            try:
                retry = exc.headers.get("Retry-After", "").strip()
                if re.fullmatch(r"\d{1,6}", retry):
                    retry_after = int(retry)
                try:
                    error = json.loads(exc.read())
                except (ValueError, UnicodeError):
                    error = None
                if isinstance(error, dict) and type(error.get("code")) is int:
                    code = error["code"]
            finally:
                exc.close()
            self._rate_limited = exc.code == 429
            raise FyersHTTPError(exc.code, operation, code, retry_after) from None
        except OSError as exc:
            reason = exc.reason if isinstance(exc, URLError) else exc
            if isinstance(reason, ssl.SSLCertVerificationError):
                raise SampleError(
                    "FYERS TLS certificate verification failed; check Python's trusted CA bundle"
                ) from None
            raise SampleError("FYERS connection failed; stopped without retry") from None
        except (ValueError, UnicodeError):
            raise SampleError("FYERS returned invalid JSON") from None
        if not isinstance(payload, dict) or payload.get("s") not in ("ok", "no_data"):
            # Provider messages may echo credentials/input. Never propagate them.
            raise SampleError("FYERS rejected the request; check authentication/Standard access")
        return payload


def _safe_tree(value: object) -> object:
    """Only retain instrument metadata fields; never arbitrary account/error fields."""
    if isinstance(value, dict):
        allowed = METADATA_KEYS | {"symbol", "expiry_dates", "futures", "options", "contracts"}
        return {k: _safe_tree(v) for k, v in value.items() if k in allowed}
    if isinstance(value, list):
        return [_safe_tree(v) for v in value]
    return value


def sanitize_response(payload: Mapping) -> dict:
    result = {
        k: payload[k]
        for k in (
            "s",
            "symbol",
            "resolution",
            "schema_version",
            "columns",
            "candles",
        )
        if k in payload
    }
    if isinstance(payload.get("data"), dict):
        result["data"] = _safe_tree(payload["data"])
    return result


def select_pair(symbols: list[str], spot_price: Decimal) -> tuple[str, str, Decimal]:
    """Discovery-list lookup only; this is not T6's strategy contract selector."""
    candidates: dict[tuple[str, Decimal], dict[str, str]] = {}
    for symbol in symbols:
        match = OPTION.fullmatch(symbol) if isinstance(symbol, str) else None
        if match:
            key = (match["expiry_code"], decimal(match["strike"]))
            candidates.setdefault(key, {})[match["right"]] = symbol
    matched = [(key, pair) for key, pair in candidates.items() if {"CE", "PE"} <= pair.keys()]
    if not matched:
        raise SampleError("No recognized same-strike expired NIFTY CE/PE pair")
    # A discovery response for one expiry must not ambiguously mix expiry encodings.
    if len({key[0] for key, _ in matched}) != 1:
        raise SampleError("Ambiguous expiry encodings in contract discovery")
    (_, strike), pair = min(matched, key=lambda item: (abs(item[0][1] - spot_price), item[0][1]))
    return pair["CE"], pair["PE"], strike


def _bar_dict(bar: Candle | None) -> dict | None:
    if bar is None:
        return None
    return {
        "symbol": bar.symbol,
        "timeframe": bar.timeframe.value,
        "timestamp": bar.timestamp.isoformat(),
        "close_time": bar.close_time.isoformat(),
        "open": str(bar.open),
        "high": str(bar.high),
        "low": str(bar.low),
        "close": str(bar.close),
        "volume": bar.volume,
        "open_interest": bar.open_interest,
    }


def collect_sample(
    client: FyersClient,
    *,
    sample_date: date,
    expiry: date,
    minutes: int = 30,
) -> dict:
    """Fetch one historical pair and return sanitized evidence, without writing files."""
    today = datetime.now(IST).date()
    if not sample_date < expiry < today:
        raise SampleError("Require sample_date < expired expiry date < today (Asia/Kolkata)")
    if sample_date.weekday() >= 5 or not 10 <= minutes <= 60 or minutes % 5:
        raise SampleError("Use a weekday sample and 10..60 minutes in five-minute multiples")
    start = datetime.combine(sample_date, time(9, 15), IST)
    end = start + timedelta(minutes=minutes)
    parameters = {
        "date_format": "0",
        "range_from": str(int(start.timestamp())),
        "range_to": str(int(end.timestamp()) - 1),
    }
    payloads = {}
    series = {}

    def fetch(label: str, symbol: str, frame: Timeframe, expired: bool) -> None:
        args = {**parameters, "symbol": symbol, "resolution": str(frame.minutes)}
        if expired:
            args.update(include_oi="1", include_greeks="0")
        else:
            args.update(cont_flag="0", oi_flag="0")
        payload = client.get("expired_history" if expired else "history", args)
        bars = map_candles(payload, symbol, frame)
        # Detect unexpected coverage rather than silently expanding the sample.
        bars = [bar for bar in bars if start <= bar.timestamp and bar.close_time <= end]
        payloads[label] = sanitize_response(payload)
        series[label] = bars

    fetch("spot_1m", SPOT, Timeframe.M1, False)
    if not series["spot_1m"] or series["spot_1m"][0].timestamp != start:
        raise SampleError("Opening spot label is not 09:15; timestamp convention is unverified")
    expiry_payload = client.get(
        "expiries",
        {
            "symbol": SPOT,
            "date_format": "1",
            "range_from": expiry.isoformat(),
            "range_to": expiry.isoformat(),
        },
    )
    try:
        expiries = expiry_payload["data"]["expiry_dates"]["options"]
        if expiry.isoformat() not in expiries:
            raise SampleError("Requested expiry absent from API discovery")
        contract_payload = client.get(
            "contracts",
            {
                "symbol": SPOT,
                "expiry_date": expiry.isoformat(),
            },
        )
        contract_data = contract_payload["data"]
        if contract_data["expiry_date"] != expiry.isoformat():
            raise SampleError("Contract discovery expiry mismatch")
        symbols = contract_data["contracts"]["options"]
        if not isinstance(symbols, list):
            raise SampleError("Invalid expired option symbol list")
    except (KeyError, TypeError):
        raise SampleError("Unrecognized FYERS discovery response") from None
    ce, pe, strike = select_pair(symbols, series["spot_1m"][0].close)
    fetch("spot_5m", SPOT, Timeframe.M5, False)
    for label, symbol in (("ce", ce), ("pe", pe)):
        fetch(label + "_1m", symbol, Timeframe.M1, True)
        fetch(label + "_5m", symbol, Timeframe.M5, True)
    synced = synchronize_minutes(
        series["spot_1m"],
        series["ce_1m"],
        series["pe_1m"],
        start=start,
        end=end,
    )
    evidence = {
        name: timestamp_evidence(series[name + "_1m"], series[name + "_5m"])
        for name in ("spot", "ce", "pe")
    }
    overlap = [bar.timestamp for bar in synced if bar.is_complete]
    metadata = {k: contract_data[k] for k in sorted(METADATA_KEYS) if k in contract_data}
    report = {
        "status": "verified_sample"
        if overlap and all(item["convention"] == "bar_open_supported" for item in evidence.values())
        else "inconclusive",
        "source": "authenticated_fyers_api",
        "captured_at": datetime.now(IST).isoformat(),
        "sample_start": start.isoformat(),
        "sample_end_exclusive": end.isoformat(),
        "spot_symbol": SPOT,
        "ce_symbol": ce,
        "pe_symbol": pe,
        "strike": str(strike),
        "expiry": expiry.isoformat(),
        "atm_reference_close": str(series["spot_1m"][0].close),
        "atm_reference_time": series["spot_1m"][0].close_time.isoformat(),
        "timestamp_evidence": evidence,
        "coverage": {
            "series": {
                name: {
                    "first_label": bars[0].timestamp.isoformat() if bars else None,
                    "last_close": bars[-1].close_time.isoformat() if bars else None,
                    "bars": len(bars),
                }
                for name, bars in series.items()
            },
            "first_complete_minute": overlap[0].isoformat() if overlap else None,
            "last_complete_minute": overlap[-1].isoformat() if overlap else None,
            "complete_minutes": len(overlap),
            "requested_minutes": minutes,
            "missing": {
                name: [bar.timestamp.isoformat() for bar in synced if getattr(bar, name) is None]
                for name in ("spot", "ce", "pe")
            },
            "scope": "Only this sampled session/window; full lookback limits are not verified",
        },
        "metadata": {
            "observed_fields": metadata,
            "lot_size_returned": any(k in metadata for k in ("lot_size", "lotSize")),
            "tick_size_returned": any(k in metadata for k in ("tick_size", "tickSize")),
            "effective_date_returned": any(
                k in metadata for k in ("effective_date", "effectiveDate", "valid_from")
            ),
            "expiry": "verified_by_expiry_and_contract_discovery",
            "historical_lot_size": "unverified; no date-effective lot-size archive checked",
            "historical_tick_size": "unverified; no date-effective tick-size archive checked",
            "effective_dates": "unverified; inspect observed_fields; archive loader belongs to T4",
        },
        "expired_history_requests_this_run": client.expired_requests,
    }
    return {
        "provenance": "authenticated_fyers_api",
        "report": report,
        "responses": {
            "expiries": sanitize_response(expiry_payload),
            "contracts": sanitize_response(contract_payload),
            **payloads,
        },
        "synchronized_minutes": [
            {
                "timestamp": bar.timestamp.isoformat(),
                "spot": _bar_dict(bar.spot),
                "ce": _bar_dict(bar.ce),
                "pe": _bar_dict(bar.pe),
            }
            for bar in synced
        ],
    }


def _data_path(value: str) -> Path:
    path = Path(value).resolve()
    if not path.is_relative_to(Path(__file__).resolve().parent):
        raise argparse.ArgumentTypeError("Sample outputs must stay inside data/")
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sample-date", required=True, type=date.fromisoformat)
    parser.add_argument("--expiry-date", required=True, type=date.fromisoformat)
    parser.add_argument("--minutes", type=int, default=30)
    parser.add_argument("--expired-budget", type=int, choices=range(0, 11), default=4)
    parser.add_argument(
        "--output", type=_data_path, default=str(Path(__file__).parent / "sample.json")
    )
    args = parser.parse_args(argv)
    try:
        client = FyersClient(
            os.environ.get("FYERS_CLIENT_ID", ""),
            os.environ.get("FYERS_ACCESS_TOKEN", ""),
            expired_budget=args.expired_budget,
        )
        sample = collect_sample(
            client,
            sample_date=args.sample_date,
            expiry=args.expiry_date,
            minutes=args.minutes,
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(sample, indent=2, default=str) + "\n")
        print(json.dumps(sample["report"], indent=2, default=str))
        return 0 if sample["report"]["status"] == "verified_sample" else 2
    except SampleError as exc:
        print(f"Sample not verified: {exc}", file=sys.stderr)
        return 2
    except OSError:
        print("Unable to save sample output", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
