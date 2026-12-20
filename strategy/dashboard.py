"""Render a self-contained, offline viewer for T3–T5 data."""

import argparse
import json
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from random import Random

from data.sample_bars import map_candles
from data.series import SessionWindow, aggregate_spot_five_minutes, synchronize_minutes
from data.storage import read_json
from models import IST, StrategyConfig, Timeframe
from strategy.indicators import IndicatorCalculator

ROOT = Path(__file__).resolve().parents[1]
CAPTURE = ROOT / "tests/data/fixtures/fyers_20261125.json"


def market(source: dict, calculator: IndicatorCalculator) -> dict:
    """Build one session from a T3 capture, preserving missing observations."""
    report = source["report"]
    window = SessionWindow(
        datetime.fromisoformat(report["sample_start"]),
        datetime.fromisoformat(report["sample_end_exclusive"]),
    )
    symbols = [report[f"{leg}_symbol"] for leg in ("spot", "ce", "pe")]
    spot, ce, pe = [
        map_candles(source["responses"][f"{leg}_1m"], symbol, Timeframe.M1)
        for leg, symbol in zip(("spot", "ce", "pe"), symbols, strict=True)
    ]
    minutes = synchronize_minutes(
        spot,
        ce,
        pe,
        windows=[window],
        spot_symbol=symbols[0],
        ce_symbol=symbols[1],
        pe_symbol=symbols[2],
    )
    bars = aggregate_spot_five_minutes(spot, windows=[window], symbol=symbols[0], as_of=window.end)
    index = {b.timestamp: b for b in bars.bars}
    prices, options = [], []
    for i, minute in enumerate(minutes):
        call = minute.ce.close if minute.ce else None
        put = minute.pe.close if minute.pe else None
        options.append(
            dict(
                time=(minute.timestamp + Timeframe.M1.delta).strftime("%H:%M"),
                ce=call,
                pe=put,
                total=call + put if minute.has_both_legs else None,
                missing=minute.spot is None,
            )
        )
        if i % 5:
            continue
        row = {"time": (minute.timestamp + Timeframe.M5.delta).strftime("%H:%M")}
        if b := index.get(minute.timestamp):
            s = calculator.update(b, as_of=b.close_time)
            row.update(
                o=b.open,
                h=b.high,
                l=b.low,
                c=b.close,
                fast=s.ema20,
                slow=s.ema50,
                atr=s.atr14,
                adx=s.adx14,
                count=s.completed_warmup_candles,
            )
        prices.append(row)
    return dict(
        date=window.start.strftime("%d %b %Y"),
        strike=report["strike"],
        expiry=report["expiry"],
        prices=prices,
        options=options,
    )


def calculator() -> IndicatorCalculator:
    """Capital is required by the shared config and unused by the indicators."""
    return IndicatorCalculator(StrategyConfig(starting_capital_inr=Decimal(1)))


def demo() -> dict:
    """Deterministic chart fixture with four preceding regular sessions."""
    rng = Random(42)
    calc = calculator()
    price = Decimal("25750")
    for day in range(5):
        start = datetime(2026, 11, 16 + day, 9, 15, tzinfo=IST)
        rows = {"spot_1m": [], "ce_1m": [], "pe_1m": []}
        for i in range(375):
            ts = start + timedelta(minutes=i)
            before = price
            price += Decimal(rng.randint(-80, 80)) / 20
            epoch = int(ts.timestamp())
            rows["spot_1m"].append(
                [epoch, before, max(before, price) + 1, min(before, price) - 1, price, 0]
            )
            for key, sign in (("ce_1m", 1), ("pe_1m", -1)):
                premium = Decimal(200) + sign * (price - 25750) / 2 - Decimal(i) / 20
                rows[key].append([epoch, premium, premium, premium, premium, 0])
        result = market(
            dict(
                report=dict(
                    sample_start=start.isoformat(),
                    sample_end_exclusive=(start + timedelta(minutes=375)).isoformat(),
                    spot_symbol="NSE:NIFTY50-INDEX",
                    ce_symbol="DEMO CE",
                    pe_symbol="DEMO PE",
                    strike="25750",
                    expiry="2026-11-24",
                ),
                responses={k: dict(s="ok", candles=v) for k, v in rows.items()},
            ),
            calc,
        )
    return result


def render(samples: list[Path], *, report: Path | None = None) -> str:
    """Load chronological T3 files and embed only chart fields."""
    calc = calculator()
    sessions = [market(read_json(path), calc) for path in samples]

    def encode(value: object) -> str:
        return json.dumps(value, default=str, allow_nan=False).replace("<", r"\u003c")

    template = Path(__file__).with_suffix(".html").read_text()
    before, after = template.split("__SESSIONS__")
    initial = read_json(report) if report else None
    return before + encode([*sessions, demo()]) + after.replace("__REPORT__", encode(initial))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("samples", nargs="*", type=Path, help="T3 JSON files, oldest first")
    parser.add_argument("--report", type=Path, help="Open directly on a local replay JSON")
    args = parser.parse_args()
    output = ROOT / "strategy/reports/dashboard.html"
    output.parent.mkdir(exist_ok=True)
    output.write_text(render(args.samples or [CAPTURE], report=args.report), encoding="utf-8")
    print(output.as_uri())
