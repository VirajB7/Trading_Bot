"""Analytic price paths for SPEC.md §2 indicator and timing boundaries."""

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from models import IST, Candle, IndicatorSnapshot, StrategyConfig, Timeframe
from strategy.indicators import IndicatorCalculator

START = datetime(2026, 12, 14, 9, 15, tzinfo=IST)
BASE = Decimal("25000.05")
CONFIG = StrategyConfig(starting_capital_inr=Decimal("100000"))


def bar(index: int, close: Decimal, radius: Decimal = Decimal(1)) -> Candle:
    """Place consecutive observations on 75-bar regular sessions starting Monday."""
    day, slot = divmod(index, 75)
    return Candle(
        symbol="NSE:NIFTY50-INDEX",
        timeframe=Timeframe.M5,
        timestamp=START + timedelta(days=day, minutes=slot * 5),
        open=close,
        high=close + radius,
        low=close - radius,
        close=close,
    )


@pytest.fixture
def trend() -> list[Candle]:
    return [bar(i, BASE + i) for i in range(251)]


def replay(bars: list[Candle]) -> list[IndicatorSnapshot]:
    calculator = IndicatorCalculator(CONFIG)
    return [calculator.update(b, as_of=b.close_time) for b in bars]


def test_warmup_counts_only_completed_bars_across_sessions(trend: list[Candle]) -> None:
    snapshots = replay(trend)
    assert [s.completed_warmup_candles for s in snapshots] == list(range(1, 252))
    assert not any(s.is_warmed_up for s in snapshots[:249])
    assert snapshots[249] == IndicatorSnapshot(
        timestamp=datetime(2026, 12, 17, 11, 15, tzinfo=IST),
        close_time=datetime(2026, 12, 17, 11, 20, tzinfo=IST),
        close=Decimal("25249.05"),
        true_range=Decimal(2),
        ema20=Decimal("25239.55"),
        ema50=Decimal("25224.55"),
        atr14=Decimal(2),
        adx14=Decimal(100),
        completed_warmup_candles=250,
        is_warmed_up=True,
    )
    assert snapshots[250].is_warmed_up


@pytest.mark.parametrize(("period", "field"), [(20, "ema20"), (50, "ema50")])
def test_ema_sma_seed_and_fractional_update(period: int, field: str) -> None:
    # A single early spike separates an SMA seed from a first-close seed.
    spike = Decimal("0.12345678901234567890")
    bars = [bar(i, BASE + spike if i == 1 else BASE) for i in range(period)]
    bars.append(bar(period, BASE - Decimal("0.35")))
    snapshots = replay(bars)
    assert all(getattr(s, field) is None for s in snapshots[: period - 1])
    seed = BASE + spike / period
    assert getattr(snapshots[period - 1], field) == seed
    expected = seed + Decimal(2) / (period + 1) * (bars[-1].close - seed)
    assert getattr(snapshots[-1], field) == expected


def test_atr_seed_includes_first_range_then_wilder_decay() -> None:
    bars = [bar(0, BASE, Decimal("4.5"))] + [bar(i, BASE) for i in range(1, 14)]
    bars.extend([bar(14, BASE + 7), bar(15, BASE + 7)])
    snapshots = replay(bars)
    assert snapshots[0].true_range == Decimal(9)
    assert all(s.atr14 is None for s in snapshots[:13])
    assert snapshots[13].atr14 == Decimal("2.5")  # (9 + 13 * 2) / 14
    assert snapshots[14].true_range == Decimal(8)
    first = Decimal("40.5") / 14
    assert snapshots[14].atr14 == first
    assert snapshots[15].atr14 == (13 * first + 2) / 14


@pytest.mark.parametrize("direction", [1, -1])
def test_adx_seed_and_reversal_in_both_directions(direction: int) -> None:
    bars = [bar(i, BASE + direction * i) for i in range(27)]
    bars.append(bar(27, BASE + direction * 19))
    bars.append(bar(28, BASE + direction * 19))
    snapshots = replay(bars)
    assert all(s.adx14 is None for s in snapshots[:27])
    # 13 DX readings of 100, then a seven-point reversal leaves DM in
    # the ratio 13:7, giving DX 30. No new movement preserves that ratio.
    assert snapshots[27].adx14 == Decimal(95)
    assert snapshots[28].adx14 == Decimal(1265) / 14


def test_adx_seed_counts_only_the_larger_side_of_outside_bars() -> None:
    # Constant closes. High expands by 14 vs low by 7 on the first move,
    # then low expands by 14 vs high by 3 on the fourteenth move.
    bars = [bar(0, BASE)]
    bars.extend(replace(bar(i, BASE), high=BASE + 15, low=BASE - 8) for i in range(1, 14))
    bars.extend(replace(bar(i, BASE), high=BASE + 18, low=BASE - 22) for i in range(14, 28))
    # Both DM seeds are 14 / 14, so all 14 DX samples must be zero.
    assert replay(bars)[-1].adx14 == Decimal(0)


def test_flat_inside_and_tied_outside_bars_do_not_create_direction() -> None:
    bars = [bar(i, BASE, Decimal(0)) for i in range(28)]
    bars.extend([bar(28, BASE, Decimal(3)), bar(29, BASE), bar(30, BASE + 1)])
    snapshots = replay(bars)
    assert snapshots[27].atr14 == Decimal(0)
    assert [s.adx14 for s in snapshots[27:30]] == [Decimal(0)] * 3
    assert snapshots[30].adx14 == Decimal(100) / 14


def test_weekend_gap_uses_previous_session_close_and_dm(trend: list[Candle]) -> None:
    friday = [replace(b, timestamp=b.timestamp + timedelta(days=4)) for b in trend[:75]]
    monday = replace(bar(0, BASE + 61), timestamp=START + timedelta(days=7))
    result = replay([*friday, monday])[-1]
    assert result.completed_warmup_candles == 76
    assert result.true_range == Decimal(14)
    assert result.atr14 == Decimal(40) / 14
    # The 13-point drop exactly offsets the preceding smoothed upward DM.
    assert result.adx14 == Decimal(1300) / 14
    assert result.ema20 == BASE + Decimal("64.5") - Decimal(7) / 21
    assert result.ema50 == BASE + Decimal("49.5") + Decimal(23) / 51


def test_unfinished_candle_cannot_change_warmup_or_values(trend: list[Candle]) -> None:
    calculator = IndicatorCalculator(CONFIG)
    for b in trend[:249]:
        calculator.update(b, as_of=b.close_time)
    pending = bar(249, BASE * 2)
    for cutoff in (pending.timestamp, pending.close_time - timedelta(microseconds=1)):
        with pytest.raises(ValueError, match="not closed"):
            calculator.update(pending, as_of=cutoff)
    completed = trend[249]
    actual = calculator.update(completed, as_of=completed.close_time)
    assert actual == replay(trend[:250])[-1]


@pytest.mark.parametrize("missing_index", [249, 250])
def test_midday_gap_preserves_indicator_state_and_waits_for_close(
    trend: list[Candle], missing_index: int
) -> None:
    calculator = IndicatorCalculator(CONFIG)
    for b in trend[:missing_index]:
        calculator.update(b, as_of=b.close_time)

    missing = trend[missing_index]
    following = bar(missing_index + 1, BASE + missing_index + 1)
    assert following.session_date == missing.session_date
    with pytest.raises(ValueError, match="not closed"):
        calculator.update(following, as_of=missing.close_time)

    actual = calculator.update(following, as_of=following.close_time)
    assert actual == replay([*trend[:missing_index], following])[-1]
    assert actual.completed_warmup_candles == missing_index + 1
    assert actual.is_warmed_up
    assert actual.true_range == Decimal(3)
    assert actual.atr14 == Decimal(29) / 14


@pytest.mark.parametrize(
    "invalid",
    [
        replace(bar(2, BASE), timeframe=Timeframe.M1),
        replace(bar(2, BASE), symbol="OTHER"),
        replace(bar(2, BASE), timestamp=START + timedelta(minutes=11)),
        replace(bar(2, BASE), timestamp=START + timedelta(minutes=10, seconds=1)),
        replace(bar(2, BASE), timestamp=START + timedelta(days=1, minutes=-5)),
        replace(bar(2, BASE), timestamp=START + timedelta(minutes=375)),
        bar(2, Decimal(0), Decimal(0)),
        bar(0, BASE),
        bar(1, BASE),
    ],
)
def test_invalid_or_repeated_bar_does_not_advance(invalid: Candle, trend: list[Candle]) -> None:
    calculator = IndicatorCalculator(CONFIG)
    for b in trend[:2]:
        calculator.update(b, as_of=b.close_time)
    with pytest.raises(ValueError):
        calculator.update(invalid, as_of=invalid.close_time)
    assert calculator.update(trend[2], as_of=trend[2].close_time) == replay(trend[:3])[-1]


def test_naive_cutoff_is_rejected(trend: list[Candle]) -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        IndicatorCalculator(CONFIG).update(trend[0], as_of=START.replace(tzinfo=None))
