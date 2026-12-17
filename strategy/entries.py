"""Completed five-minute NIFTY signals (SPEC.md §§1–2)."""

from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import pairwise

from data.metadata import ContractRecord, TradingCalendar
from models import (
    IST,
    AccountState,
    BasketIntent,
    BasketNumber,
    Candle,
    DailySessionState,
    EntryReason,
    IndicatorSnapshot,
    OpeningRange,
    RiskMode,
    StraddlePair,
    StrategyConfig,
    Timeframe,
    ensure_ist,
)
from strategy.contracts import select_atm_pair, select_expiry
from strategy.exits import basket_limits

Observation = tuple[Candle, IndicatorSnapshot]
PremiumEstimate = Callable[[StraddlePair, int, datetime], Decimal | None]


def opening_range(
    bars: Sequence[Candle], config: StrategyConfig, *, as_of: datetime
) -> OpeningRange | None:
    """Freeze only a complete, ordered opening window of five-minute spot bars."""
    now = ensure_ist(as_of)
    start = datetime.combine(now.date(), config.opening_range_start, IST)
    end = datetime.combine(now.date(), config.opening_range_end, IST)
    if now < end:
        return None
    window = [b for b in bars if start <= b.timestamp < end]
    expected = start
    for bar in window:
        if (
            bar.symbol != "NSE:NIFTY50-INDEX"
            or bar.timeframe is not Timeframe.M5
            or bar.timestamp != expected
        ):
            return None
        expected = bar.close_time
    if not window or expected != end:
        return None
    return OpeningRange(now.date(), max(b.high for b in window), min(b.low for b in window), end)


def _setup(
    history: Sequence[Observation], number: BasketNumber, orb: OpeningRange | None
) -> EntryReason | None:
    current = history[-1][1]
    previous = history[-2][1]
    lag = history[-4][1]
    fast, slow, atr, adx = current.ema20, current.ema50, current.atr14, current.adx14
    if fast is None or slow is None or atr is None or adx is None or lag.ema20 is None:
        return None
    bullish = current.close > fast > slow and fast > lag.ema20
    bearish = current.close < fast < slow and fast < lag.ema20
    if number is BasketNumber.FIRST:
        if orb is None or adx < 20 or previous.atr14 is None:
            return None
        if current.true_range < Decimal("1.25") * previous.atr14:
            return None
        buffer = Decimal("0.10") * atr
        if bullish and previous.close <= orb.high + buffer < current.close:
            return EntryReason.BASKET1_BULLISH_EXPANSION
        if bearish and previous.close >= orb.low - buffer > current.close:
            return EntryReason.BASKET1_BEARISH_EXPANSION
    else:
        if (
            adx < 25
            or lag.adx14 is None
            or adx <= lag.adx14
            or lag.atr14 is None
            or atr <= lag.atr14
            or abs(fast - slow) < Decimal("0.5") * atr
        ):
            return None
        prior = history[-13:-1]
        if bullish and current.close > max(b.high for b, _ in prior):
            return EntryReason.BASKET2_BULLISH_CONTINUATION
        if bearish and current.close < min(b.low for b, _ in prior):
            return EntryReason.BASKET2_BEARISH_CONTINUATION
    return None


def evaluate_entry(
    history: Sequence[Observation],
    state: DailySessionState,
    account: AccountState,
    config: StrategyConfig,
    calendar: TradingCalendar,
    records: Sequence[ContractRecord],
    *,
    as_of: datetime,
    estimate_premium: PremiumEstimate | None = None,
) -> BasketIntent | None:
    """Evaluate ordered (spot bar, T5 snapshot) pairs at an exact five-minute close.

    Supply the session plus at least 12 preceding bars for early continuations.
    A gap between bars of the same session blocks a signal within the lookback.
    Percentage mode needs a signal-time estimate of the total gross premium for
    the pair and per-leg quantity. Risk must recheck cash, fees and fill sizing.
    """
    now = ensure_ist(as_of)
    if (
        state.session_date != now.date()
        or state.session_locked
        or account.account_shutdown
        or state.open_basket is not None
        or state.baskets_entered >= config.max_baskets_per_day
        or now.minute % 5
        or now.second
        or now.microsecond
    ):
        return None
    number = BasketNumber(state.baskets_entered + 1)
    if number is BasketNumber.FIRST:
        if not config.first_entry_start <= now.time() <= config.first_entry_end:
            return None
        lots = config.first_basket_lots
    else:
        if state.last_exit_time is None or now.time() >= config.second_entry_cutoff:
            return None
        closed = ensure_ist(state.last_exit_time)
        if closed.date() != now.date() or now - closed < timedelta(
            minutes=config.second_entry_cooldown_minutes
        ):
            return None
        lots = config.second_basket_lots

    completed = [(b, s) for b, s in history if b.close_time <= now]
    required = 4 if number is BasketNumber.FIRST else 13
    if len(completed) < required or completed[-1][0].close_time != now:
        return None
    lookback = completed[-required:]
    previous = None
    for bar, snapshot in lookback:
        if (
            bar.timeframe is not Timeframe.M5
            or bar.symbol != "NSE:NIFTY50-INDEX"
            or bar.timestamp != snapshot.timestamp
            or bar.close_time != snapshot.close_time
            or bar.close != snapshot.close
            or (previous is not None and bar.timestamp <= previous.timestamp)
        ):
            raise ValueError("Expected ordered five-minute spot bars with matching T5 snapshots")
        previous = bar
    if any(
        earlier.session_date == later.session_date and earlier.close_time != later.timestamp
        for (earlier, _), (later, _) in pairwise(lookback)
    ):
        return None
    current = completed[-1][1]
    if not current.is_warmed_up or current.completed_warmup_candles < config.warmup_candles:
        return None
    orb = None
    if number is BasketNumber.FIRST:
        orb = state.opening_range
        if orb is None:
            orb = opening_range([b for b, _ in completed], config, as_of=now)
        elif (
            orb.session_date != now.date()
            or orb.frozen_at != datetime.combine(now.date(), config.opening_range_end, IST)
            or orb.frozen_at > now
        ):
            return None
    reason = _setup(lookback, number, orb)
    if reason is None:
        return None

    expiry = select_expiry(calendar, now.date(), config.min_expiry_sessions_after_today)
    pair = select_atm_pair(records, now.date(), expiry, current.close)
    quantity = lots * pair.lot_size
    premium = None
    if config.risk_mode is RiskMode.PREMIUM_PCT:
        if estimate_premium is None:
            return None
        premium = estimate_premium(pair, quantity, now)
        if premium is None:
            return None
    risk, target = basket_limits(config, number, premium)
    if risk > state.remaining_risk_budget(config):
        return None
    return BasketIntent(
        intent_id=f"NIFTY-{now.isoformat()}-{number.value}",
        basket_number=number,
        ce_contract_id=pair.ce.contract_id,
        pe_contract_id=pair.pe.contract_id,
        ce_contract=pair.ce,
        pe_contract=pair.pe,
        lots=lots,
        quantity_per_leg=quantity,
        entry_reason=reason,
        decision_time=now,
        spot_price_at_signal=current.close,
        planned_risk_inr=risk,
        planned_target_inr=target,
    )
