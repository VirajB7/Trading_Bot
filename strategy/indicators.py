"""Streaming indicators for completed five-minute spot bars (SPEC.md §2)."""

from dataclasses import dataclass
from datetime import datetime, time
from decimal import Decimal

from models import ZERO, Candle, IndicatorSnapshot, StrategyConfig, Timeframe, ensure_ist


@dataclass
class _SeededAverage:
    """Accumulate an SMA seed, then apply either EMA or Wilder smoothing."""

    period: int
    wilder: bool = False
    _count: int = 0
    _total: Decimal = ZERO
    _value: Decimal | None = None

    def update(self, sample: Decimal) -> Decimal | None:
        if self._value is None:
            self._total += sample
            self._count += 1
            if self._count == self.period:
                self._value = self._total / self.period
        elif self.wilder:
            self._value = (self._value * (self.period - 1) + sample) / self.period
        else:
            self._value += (sample - self._value) * 2 / (self.period + 1)
        return self._value


class IndicatorCalculator:
    """Keep one instance per spot stream across all regular sessions.

    Feed bars in strictly increasing order, using the exchange calendar upstream.
    Gaps add no observations. The first bar contributes high minus low to ATR,
    but directional movement requires a preceding bar. With default periods,
    ATR starts on bar 14, DX on 15 and ADX on 28. Seeded values are visible
    during warmup; consumers must check is_warmed_up before trading.
    """

    def __init__(self, config: StrategyConfig, *, symbol: str = "NSE:NIFTY50-INDEX") -> None:
        periods = (
            config.ema_fast_period,
            config.ema_slow_period,
            config.atr_period,
            config.adx_period,
            config.warmup_candles,
        )
        if any(type(period) is not int or period < 1 for period in periods):
            raise ValueError("Indicator periods and warmup must be positive integers")
        self._symbol = symbol
        self._warmup = config.warmup_candles
        self._previous: Candle | None = None
        self._count = 0
        self._fast = _SeededAverage(config.ema_fast_period)
        self._slow = _SeededAverage(config.ema_slow_period)
        self._atr = _SeededAverage(config.atr_period, wilder=True)
        self._plus_dm = _SeededAverage(config.adx_period, wilder=True)
        self._minus_dm = _SeededAverage(config.adx_period, wilder=True)
        self._adx = _SeededAverage(config.adx_period, wilder=True)

    def _update_adx(self, bar: Candle, previous: Candle) -> Decimal | None:
        up = bar.high - previous.high
        down = previous.low - bar.low
        plus = self._plus_dm.update(up if up > down and up > ZERO else ZERO)
        minus = self._minus_dm.update(down if down > up and down > ZERO else ZERO)
        if plus is None or minus is None:
            return None

        # The common true-range divisor in +DI and -DI cancels in DX.
        total = plus + minus
        dx = 100 * abs(plus - minus) / total if total else ZERO
        return self._adx.update(dx)

    def update(self, bar: Candle, *, as_of: datetime) -> IndicatorSnapshot:
        """Consume one closed bar. Reject pending or invalid input before advancing."""
        if bar.timeframe is not Timeframe.M5 or bar.symbol != self._symbol:
            raise ValueError("Expected a five-minute candle for the configured spot symbol")
        if bar.close_time > ensure_ist(as_of, "as_of"):
            raise ValueError("Candle has not closed at as_of")
        start = bar.timestamp.time()
        if (
            not time(9, 15) <= start < time(15, 30)
            or start.minute % 5
            or start.second
            or start.microsecond
        ):
            raise ValueError("Expected a five-minute boundary within the regular session")
        if bar.close <= ZERO:
            raise ValueError("Spot close must be positive")
        previous = self._previous
        if previous is not None and bar.timestamp <= previous.timestamp:
            raise ValueError("Candle timestamps must be strictly increasing")

        true_range = bar.high - bar.low
        adx = None
        if previous is not None:
            true_range = max(bar.high, previous.close) - min(bar.low, previous.close)
            adx = self._update_adx(bar, previous)

        fast = self._fast.update(bar.close)
        slow = self._slow.update(bar.close)
        atr = self._atr.update(true_range)
        self._previous = bar
        self._count += 1
        return IndicatorSnapshot(
            timestamp=bar.timestamp,
            close_time=bar.close_time,
            close=bar.close,
            true_range=true_range,
            ema20=fast,
            ema50=slow,
            atr14=atr,
            adx14=adx,
            completed_warmup_candles=self._count,
            is_warmed_up=self._count >= self._warmup and None not in (fast, slow, atr, adx),
        )
