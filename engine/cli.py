"""Offline T10 entry point. See engine/README.md for the T4 request index."""

import argparse
from collections import defaultdict
from collections.abc import Callable, Sequence
from datetime import date, datetime, time
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from data.cache import CacheStore, DownloadRequest
from data.metadata import load_calendar, load_contracts
from data.storage import DataError, read_json, write_json
from engine import ReplayData, ReplayResult, compare_risk_modes, run_replay, split_sessions
from models import IST, Candle, RiskMode, StrategyConfig, Timeframe


def _cache_reader(
    root: Path, index: Path, holdout: date | None
) -> Callable[[date, str], Sequence[Candle]]:
    """Select requests by metadata before opening any historical price artifacts."""
    store = CacheStore(root)
    completed = store.load_state().completed
    requests: dict[str, list[DownloadRequest]] = defaultdict(list)
    try:
        for item in read_json(index):
            req = DownloadRequest(
                item["symbol"],
                datetime.fromisoformat(item["start"]),
                datetime.fromisoformat(item["end_exclusive"]),
                item["expired"],
                Timeframe(item["timeframe"]),
            )
            if req.timeframe is Timeframe.M1:
                requests[req.symbol].append(req)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise DataError("Expected a JSON array of T4 DownloadRequest records") from exc

    @lru_cache(maxsize=256)
    def chunk(req: DownloadRequest) -> dict[date, list[Candle]]:
        if holdout and req.end > datetime.combine(holdout, time(9, 15), IST):
            raise DataError(f"Cache chunk spans the holdout boundary at {holdout}: {req.symbol}")
        if req.key not in completed:
            raise DataError(f"Uncheckpointed T4 request for {req.symbol} at {req.start}")
        bars = store.load_artifact(req)
        if bars is None:
            raise DataError(f"Missing T4 artifact for {req.symbol} at {req.start}")
        grouped = defaultdict(list)
        for bar in bars:
            grouped[bar.session_date].append(bar)
        return grouped

    def candles(day: date, symbol: str) -> list[Candle]:
        start = datetime.combine(day, time(9, 15), IST)
        end = datetime.combine(day, time(15, 30), IST)
        return [
            bar
            for req in requests[symbol]
            if req.start < end and req.end > start
            for bar in chunk(req).get(day, ())
        ]

    return candles


def _save(result: ReplayResult, path: Path, run: str, holdout: date) -> None:
    report = result.report()
    report.update(run=run, holdout_start=holdout.isoformat())
    write_json(path, report)
    print(f"{result.config.risk_mode.value} • {run} • {path}")
    print(
        "             Trades  Invalid     Net INR  Expectancy    Win %      PF"
        "      DD INR    DD %   Floor   Skips"
    )
    for name, group in report["metrics"].items():
        pf = group["profit_factor"]
        factor = "n/a" if pf is None else f"{Decimal(pf):.2f}"
        print(
            f"  {name:<10} {group['trades']:>6} {group['invalidated']:>8}"
            f" {Decimal(group['net_pnl']):>11.2f} {Decimal(group['expectancy']):>11.2f}"
            f" {Decimal(group['win_rate_pct']):>8.2f} {factor:>7}"
            f" {Decimal(group['max_drawdown_inr']):>11.2f}"
            f" {Decimal(group['max_drawdown_pct']):>7.2f}"
            f" {group['profit_floor_breaches']:>7} {group['skipped_entries']:>7}"
        )
    for reason, count in report["skipped_by_reason"].items():
        print(f"  Skipped {count} × {reason}")
    if report["incomplete_spot_groups"]:
        print(f"  Incomplete spot groups: {len(report['incomplete_spot_groups'])}")
    if report["account_shutdown_at"]:
        print(f"  Account shutdown at {report['account_shutdown_at']} IST")


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "run",
        choices=("in-sample", "compare", "stress", "oos"),
        help="Only oos evaluates the final 25%%. Stress doubles slippage.",
    )
    parser.add_argument("--calendar", type=Path, required=True, help="T4 trading calendar JSON")
    parser.add_argument("--contracts", type=Path, required=True, help="T4 contract CSV")
    parser.add_argument("--cache", type=Path, required=True, help="Offline T4 CacheStore root")
    parser.add_argument(
        "--requests", type=Path, required=True, help="JSON array of request records"
    )
    parser.add_argument(
        "--start",
        type=date.fromisoformat,
        required=True,
        help="First date of verified common history, inclusive",
    )
    parser.add_argument(
        "--end",
        type=date.fromisoformat,
        required=True,
        help="Last date of verified common history, including holdout",
    )
    parser.add_argument(
        "--warmup-from",
        type=date.fromisoformat,
        help="Optional first date of earlier spot-only history",
    )
    parser.add_argument("--capital", required=True, help="Starting capital in INR")
    parser.add_argument(
        "--mode",
        choices=[m.value for m in RiskMode],
        help="Default fixed_inr. Compare runs both modes.",
    )
    parser.add_argument("--output-dir", type=Path, default=Path("reports"))
    args = parser.parse_args(argv)
    if args.run == "compare" and args.mode:
        parser.error("compare already runs both modes")
    try:
        config = StrategyConfig(
            Decimal(args.capital),
            risk_mode=RiskMode(args.mode or RiskMode.FIXED_INR),
            slippage_multiplier=Decimal(2 if args.run == "stress" else 1),
        )
        calendar = load_calendar(args.calendar)
        first = args.warmup_from or args.start
        if not calendar.covered_from <= first <= args.start <= args.end <= calendar.covered_through:
            parser.error("Require ordered warmup/start/end within calendar coverage")
        train, test = split_sessions([d for d in calendar.sessions if args.start <= d <= args.end])
        warmup = tuple(d for d in calendar.sessions if first <= d < args.start)
        trade = train
        if args.run == "oos":
            warmup += train
            trade = test
        data = ReplayData(
            calendar,
            load_contracts(args.contracts),
            _cache_reader(args.cache, args.requests, None if args.run == "oos" else test[0]),
        )
        print(
            f"Trading {trade[0]} through {trade[-1]} ({len(trade)} sessions), "
            f"warmup {len(warmup)} sessions, holdout starts {test[0]}"
        )
        if args.run == "compare":
            results = compare_risk_modes(data, config, trade_sessions=trade, warmup_sessions=warmup)
        else:
            results = {
                config.risk_mode: run_replay(
                    data, config, trade_sessions=trade, warmup_sessions=warmup
                )
            }
        for mode, result in results.items():
            path = args.output_dir / f"{args.run}-{mode.value}.json"
            _save(result, path, args.run, test[0])
    except (ValueError, OSError, ArithmeticError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
