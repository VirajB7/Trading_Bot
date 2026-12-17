"""Prepare a FYERS T4 replay dataset, then resume quota-limited option downloads."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from pathlib import Path

from data.cache import (
    EXPIRED_DAILY_LIMIT,
    CacheStore,
    DownloadRequest,
    HistoricalDownloader,
    QuotaExceeded,
)
from data.discovery import (
    DAY,
    dates,
    discover_calendar,
    discover_contracts,
    holidays,
    load_rules,
    parse_symbol,
    write_contracts,
)
from data.fyers_sample import SPOT, FyersClient, FyersHTTPError
from data.planning import CLOSE, MAX_DAYS, OPEN, candidates, option_chunks, probe_spot, publish_spot
from data.sample_bars import SampleError
from data.storage import DataError, exclusive_lock, read_json, write_json
from engine.market import split_sessions
from models import IST, Timeframe

ROOT = Path("data_cache")


class _Offline:
    """Cache misses must stop before any transport is opened."""

    def get(self, operation: str, parameters: Mapping[str, str]) -> dict:
        raise DataError(f"Missing cached {operation} data for offline preparation")


def _client(budget: int) -> FyersClient:
    """Read only the two required values. Never execute .env or export its contents."""
    credentials = {
        name: os.getenv(name, "").strip() for name in ("FYERS_CLIENT_ID", "FYERS_ACCESS_TOKEN")
    }
    path = Path(".env")
    if not all(credentials.values()) and path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.strip().removeprefix("export ").partition("=")
            key = key.strip()
            if sep and key in credentials and not credentials[key]:
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                    value = value[1:-1]
                credentials[key] = value
    if any(not v.isascii() or not v.isprintable() for v in credentials.values()):
        raise DataError("Invalid FYERS credentials")
    return FyersClient(
        credentials["FYERS_CLIENT_ID"], credentials["FYERS_ACCESS_TOKEN"], expired_budget=budget
    )


def prepare(args: argparse.Namespace) -> None:
    """Discover the verified spot window and publish split, spot-only replay inputs."""
    today = datetime.now(IST).date()
    end = args.end or today - DAY
    if end >= today or not 1 <= args.lookback_days <= 365 or args.warmup_sessions < 1:
        raise DataError("Require a past --end, 1..365 lookback days and positive warmup sessions")
    first = end - (args.lookback_days - 1) * DAY
    rules, excluded = load_rules(args.lot_rules), holidays(args.holidays)
    api = _Offline() if args.offline else _client(0)
    store = CacheStore(args.cache)
    probes = CacheStore(args.cache.with_name(args.cache.name + "-spot-probes"))
    before = probes.load_state().completed
    requests, spot = probe_spot(HistoricalDownloader(api, probes), first, end)
    observed = sorted(spot)
    missing = [str(d) for d in dates(first, end) if d.weekday() < 5 and d not in spot]
    if missing:
        print("Review weekdays without regular spot candles:", ", ".join(missing))
    if len(observed) < args.warmup_sessions + 2:
        raise DataError("Need warmup plus at least two observed trading sessions")
    start = observed[args.warmup_sessions]
    calendar = discover_calendar(
        api,
        observed,
        end,
        excluded,
        offline=args.offline,
        snapshot=store.root / "expiries" / f"{observed[0]}_{end}.json",
    )
    # The expired-contract endpoints may stop before yesterday. Count the two
    # required subsequent sessions through the last actually discovered expiry.
    last_index = calendar.sessions.index(calendar.expiries[-1])
    trade = [d for d in calendar.sessions[: max(0, last_index - 1)] if start <= d <= end]
    if len(trade) < 2:
        raise DataError("Insufficient trading sessions with an eligible FYERS expiry")
    if trade[-1] < observed[-1]:
        print(f"Spot through {observed[-1]}; no eligible expiry after replay end {trade[-1]}")
    _, test = split_sessions(trade)
    holdout = test[0]
    published = publish_spot(probes, store, requests, spot, holdout)
    records = discover_contracts(api, calendar, start, rules, store.root / "listings")
    needed = candidates(spot, calendar, records, start, trade[-1])
    planned = option_chunks(needed, holdout)
    expiries = {r.contract.contract_id: r.contract.expiry for r in records}
    train = sum(req.start.date() < holdout for req in planned)
    days = (len(planned) + EXPIRED_DAILY_LIMIT - 1) // EXPIRED_DAILY_LIMIT
    plan = {
        "warmup_from": str(observed[0]),
        "last_spot_session": str(observed[-1]),
        "start": str(start),
        "end": str(trade[-1]),
        "holdout_start": str(holdout),
        "missing_weekdays": missing,
        "spot_requests": [req.record() for req in published],
        "requests": [
            {
                **req.record(),
                "window": "train" if req.start.date() < holdout else "oos",
                "expiry": str(expiries[req.symbol]),
            }
            for req in planned
        ],
    }
    out = args.output_dir
    write_json(
        out / "calendar.json",
        {
            "source": calendar.source,
            "covered_from": str(calendar.covered_from),
            "covered_through": str(calendar.covered_through),
            "sessions": list(map(str, calendar.sessions)),
            "expiries": list(map(str, calendar.expiries)),
        },
    )
    write_contracts(out / "contracts.csv", records)
    # Restore matching option checkpoints on re-preparation without opening option prices.
    done = store.load_state().completed
    index = published + [r for r in planned if r.key in done]
    write_json(out / "requests.json", [r.record() for r in index])
    write_json(out / "option_plan.json", plan)
    print(f"--warmup-from {observed[0]} --start {start} --end {trade[-1]}")
    print(f"holdout_start={holdout}")
    print(
        f"Spot chunks fetched: {sum(r.key not in before for r in requests)} "
        f"({len(requests)} probes, {len(published)} replay chunks)"
    )
    print(
        f"expired_history planned: {len(planned)} (train={train}, oos={len(planned) - train}); "
        f"{days} days at {EXPIRED_DAILY_LIMIT}/day. No expired history requested."
    )


def _request(row: dict) -> DownloadRequest:
    return DownloadRequest(
        row["symbol"],
        datetime.fromisoformat(row["start"]),
        datetime.fromisoformat(row["end_exclusive"]),
        row["expired"],
        Timeframe(row["timeframe"]),
    )


def _read_plan(path: Path) -> tuple[list[DownloadRequest], dict[DownloadRequest, str]]:
    """Reject malformed, mixed-window or overlapping requests before reserving quota."""
    if not path.is_file():
        raise DataError(
            "Option plan missing. Finish 'python3 -m data.prepare prepare' or check --plan"
        )
    plan = read_json(path)
    try:
        boundary = datetime.combine(date.fromisoformat(plan["holdout_start"]), OPEN, IST)
        start, end = date.fromisoformat(plan["start"]), date.fromisoformat(plan["end"])
        spot = [_request(row) for row in plan["spot_requests"]]
        options = {}
        for row in plan["requests"]:
            req = _request(row)
            expiry = date.fromisoformat(row["expiry"])
            parse_symbol(req.symbol, expiry)
            if req.end.date() >= expiry or expiry >= datetime.now(IST).date():
                raise DataError(f"Require a pre-expiry range and an expired option ({expiry})")
            if req in options:
                raise DataError("Duplicate option request in plan")
            options[req] = row["window"]
        if not spot or not start < boundary.date() <= end < datetime.now(IST).date():
            raise DataError("Invalid plan coverage")
        previous = {}
        for req in sorted([*spot, *options], key=lambda r: r.start):
            if (
                req.start.time() != OPEN
                or req.end.time() != CLOSE
                or req.timeframe is not Timeframe.M1
                or (req.end - req.start).days >= MAX_DAYS
                or req.start < boundary < req.end
                or previous.get(req.symbol, req.start) > req.start
            ):
                raise DataError("Invalid chunk, overlap or holdout crossing in option plan")
            previous[req.symbol] = req.end
            if req in options:
                window = "train" if req.start < boundary else "oos"
                if (
                    not req.expired
                    or options[req] != window
                    or not start <= req.start.date() <= req.end.date() <= end
                ):
                    raise DataError("Invalid expired option request or window")
            elif req.expired or req.symbol != SPOT:
                raise DataError("Invalid spot request in option plan")
        return spot, options
    except DataError:
        raise
    except (KeyError, ValueError, TypeError, AttributeError):
        raise DataError("Invalid option plan; run prepare first") from None


def fetch_options(args: argparse.Namespace) -> None:
    """Resume from the ledger and reconcile a crash between checkpoint and index writes."""
    store = CacheStore(args.cache)
    spot, options = _read_plan(args.plan)
    state = store.load_state()
    completed = [r for r in options if r.key in state.completed]
    expected = dict.fromkeys(spot + completed)
    for req in expected:
        if req.key not in state.completed or not store.artifact_path(req).is_file():
            raise DataError("Missing checkpoint or artifact; check --cache before downloading")
    existing = read_json(args.requests) if args.requests.exists() else []
    try:
        if not isinstance(existing, list) or any(_request(row) not in expected for row in existing):
            raise DataError("Request index does not match plan and cache")
    except (KeyError, TypeError, AttributeError):
        raise DataError("Invalid request index") from None
    index = [r.record() for r in expected]
    selected = [
        r
        for r in options
        if args.window in ("all", options[r])
        and (args.from_date is None or r.end.date() >= args.from_date)
    ]
    pending = [r for r in selected if r not in expected]
    if args.from_date:
        pending.sort(key=lambda r: r.end, reverse=True)
    budget = min(
        args.max_requests,
        max(0, EXPIRED_DAILY_LIMIT - state.expired_attempts.get(str(datetime.now(IST).date()), 0)),
    )
    fetched = 0
    if args.dry_run:
        print(f"Dry run: {min(len(pending), budget)} requests available this run")
        for r in pending[:budget]:
            print(options[r], r.symbol, r.start.date(), r.end.date())
    else:
        if existing != index:
            write_json(args.requests, index)
        if pending and budget:
            downloader = HistoricalDownloader(_client(budget), store)
            for req in pending[:budget]:
                try:
                    bars = downloader.fetch(req)
                except QuotaExceeded:
                    print("Daily expired-history quota reached")
                    break
                except FyersHTTPError as exc:
                    if exc.status != 429:
                        raise
                    print(exc)
                    break
                index.append(req.record())
                write_json(args.requests, index)
                fetched += 1
                if not bars:
                    print(f"Review empty option response: {req.symbol} {req.start.date()}")
        if pending and not budget:
            print("Daily expired-history quota reached")
    remaining = len(pending) - fetched
    print(
        f"Selected: {len(selected) - remaining} completed / {remaining} remaining; "
        f"total: {len(completed) + fetched} completed / {len(options) - len(completed) - fetched} "
        "remaining"
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("prepare", help="Probe spot and plan with zero expired budget")
    setup.add_argument(
        "--end", type=date.fromisoformat, help="Last probe date (default yesterday IST)"
    )
    setup.add_argument("--lookback-days", type=int, default=365)
    setup.add_argument("--warmup-sessions", type=int, default=5)
    setup.add_argument("--holidays", type=Path)
    setup.add_argument("--lot-rules", type=Path)
    setup.add_argument(
        "--offline", action="store_true", help="Rebuild from cached probes and listings"
    )
    setup.add_argument("--output-dir", type=Path, default=ROOT)
    setup.add_argument("--cache", type=Path, help="Default: OUTPUT_DIR/fyers")
    fetch = commands.add_parser("fetch-options", help="Resume the prepared plan within daily quota")
    fetch.add_argument("--cache", type=Path, default=ROOT / "fyers")
    fetch.add_argument("--plan", type=Path, default=ROOT / "option_plan.json")
    fetch.add_argument("--requests", type=Path, default=ROOT / "requests.json")
    fetch.add_argument("--max-requests", type=int, choices=range(1, 11), default=10)
    fetch.add_argument("--window", choices=("all", "train", "oos"), default="all")
    fetch.add_argument(
        "--from-date",
        type=date.fromisoformat,
        help="Only overlapping or later chunks, newest first",
    )
    fetch.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            args.cache = args.cache or args.output_dir / "fyers"
            with exclusive_lock(args.cache / "prepare.lock"):
                prepare(args)
        elif args.dry_run:
            fetch_options(args)
        else:
            with exclusive_lock(args.cache / "prepare.lock"):
                fetch_options(args)
    except (DataError, SampleError) as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        return 2
    except (OSError, ValueError, ArithmeticError):
        print("Stopped: invalid input, date range or local file error", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
