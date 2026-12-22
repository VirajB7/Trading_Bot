"""Signal boundaries, metadata selection, and completed-bar integrity."""

from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal as D

import pytest

from data.metadata import ContractRecord, TradingCalendar
from data.storage import DataError
from models import (
    IST,
    AccountState,
    BasketNumber,
    Candle,
    DailySessionState,
    EntryReason,
    OptionContract,
    OptionType,
    OrderSide,
    RiskMode,
    StrategyConfig,
    Timeframe,
)
from strategy.contracts import select_atm_pair, select_expiry
from strategy.entries import Observation, evaluate_entry, opening_range
from strategy.indicators import IndicatorCalculator
from strategy.v2 import StrategyV2Config

DAY = date(2026, 12, 18)
START = datetime(2026, 12, 18, 9, 15, tzinfo=IST)
DATES = tuple(DAY + timedelta(days=i) for i in (0, 4, 5, 6))
CAL = TradingCalendar(DAY, DATES[-1], DATES, DATES[1:], "fixture")
CFG = StrategyConfig(D("100000"))
ACCOUNT = AccountState.initialize(CFG.starting_capital_inr)
RECORDS = tuple(
    ContractRecord(
        OptionContract(
            f"{strike}{right.value}", "NIFTY", DATES[2], D(strike), right, 75, D("0.05"), DAY
        ),
        None,
        "fixture",
    )
    for strike in (25100, 25000, 24900)
    for right in OptionType
)


def history(count=4, direction=1, jump=25, *, pullbacks=False, prior_bars=0) -> list[Observation]:
    """Four sessions of trend followed by today's consolidation and breakout."""
    calc = IndicatorCalculator(CFG)
    result = []
    for i in range(-300, count):
        day, slot = divmod(i, 75)
        stamp = START + timedelta(days=day, minutes=slot * 5)
        offset = min(i, 0)
        if pullbacks:
            remaining = count - 1 - i
            offset = -remaining + (2 if remaining > 3 and remaining % 2 else 0)
        close = D(25000 + direction * (jump if i == count - 1 else offset))
        bar = Candle("NSE:NIFTY50-INDEX", Timeframe.M5, stamp, close, close + 1, close - 1, close)
        snap = calc.update(bar, as_of=bar.close_time)
        if i >= -prior_bars:
            result.append((bar, snap))
    return result


def entry(rows, state=None, **kwargs):
    return evaluate_entry(
        rows,
        state or DailySessionState(DAY),
        kwargs.pop("account", ACCOUNT),
        kwargs.pop("config", CFG),
        CAL,
        RECORDS,
        as_of=kwargs.pop("as_of", rows[-1][0].close_time),
        **kwargs,
    )


def second(rows, minutes=15, **kwargs):
    return DailySessionState(
        DAY,
        baskets_entered=1,
        last_exit_time=rows[-1][0].close_time - timedelta(minutes=minutes),
        **kwargs,
    )


def test_opening_range_requires_complete_window_and_freezes():
    bars = [b for b, _ in history()]
    bars[0] = replace(bars[0], high=D(25005))
    bars[1] = replace(bars[1], low=D(24990))
    end = bars[2].close_time
    assert opening_range(bars, CFG, as_of=end - timedelta(seconds=1)) is None
    assert opening_range(bars[1:], CFG, as_of=end) is None
    assert opening_range([bars[0], bars[0], *bars[2:]], CFG, as_of=end) is None
    orb = opening_range(bars, CFG, as_of=end)
    assert (orb.high, orb.low, orb.frozen_at) == (D(25005), D(24990), end)
    assert opening_range(bars, CFG, as_of=bars[-1].close_time) == orb


def test_expiry_counts_only_sessions_after_friday_with_monday_holiday():
    assert select_expiry(CAL, DAY) == DATES[2]
    normal = replace(CAL, sessions=(DAY, DAY + timedelta(days=3), *DATES[1:]))
    assert select_expiry(normal, DAY) == DATES[1]
    with pytest.raises(DataError):
        select_expiry(CAL, DATES[-2])


def test_atm_tie_effective_dates_and_missing_leg():
    future = replace(
        RECORDS[0].contract, contract_id="future", strike=D(25050), effective_date=DATES[1]
    )
    expired = replace(future, contract_id="old", effective_date=DAY - timedelta(days=1))
    records = (
        *RECORDS,
        ContractRecord(future, None, "fixture"),
        ContractRecord(expired, DAY, "fixture"),
    )
    pair = select_atm_pair(records, DAY, DATES[2], D(25050))
    assert (pair.strike, pair.lot_size, pair.tick_size) == (D(25000), 75, D("0.05"))
    assert select_atm_pair(records, DAY, DATES[2], D("25050.01")).strike == D(25100)
    for bad in (RECORDS[1:], (*RECORDS, RECORDS[0])):
        with pytest.raises(DataError):
            select_atm_pair(bad, DAY, DATES[2], D(25100))


@pytest.mark.parametrize(
    "direction, reason",
    [(1, EntryReason.BASKET1_BULLISH_EXPANSION), (-1, EntryReason.BASKET1_BEARISH_EXPANSION)],
)
@pytest.mark.parametrize("count", [4, 21])
def test_first_both_inclusive_endpoints(direction, reason, count):
    rows = history(count, direction)
    intent = entry(rows)
    assert intent.entry_reason is reason
    assert intent.basket_number is BasketNumber.FIRST
    assert intent.side is OrderSide.BUY
    assert (intent.lots, intent.quantity_per_leg) == (2, 150)
    assert (intent.planned_risk_inr, intent.planned_target_inr) == (1500, 3000)
    assert intent.decision_time == rows[-1][0].close_time
    assert intent.ce_contract.strike == intent.pe_contract.strike == 25000


def test_no_future_stale_or_mismatched_signal():
    rows = history()
    now = rows[-1][0].close_time
    future = history(5, -1, 200)[-1]
    assert entry(rows + [future], as_of=now) == entry(rows)
    assert entry(rows, as_of=now - timedelta(seconds=1)) is None
    assert entry(rows, as_of=now + timedelta(minutes=5)) is None
    with pytest.raises(ValueError, match="matching"):
        entry([*rows[:-1], (rows[-1][0], future[1])])
    assert entry(history(3)) is None
    assert entry(history(22)) is None


def test_expansion_boundaries_and_warmup():
    rows = history()
    bar, s = rows[-1]

    def signal(**changes):
        return entry([*rows[:-1], (bar, replace(s, **changes))])

    threshold = D("1.25") * rows[-2][1].atr14
    assert signal(adx14=D(20), true_range=threshold)
    assert signal(adx14=D("19.99")) is None
    assert signal(true_range=threshold - D("0.01")) is None
    assert signal(atr14=D(240)) is None  # close exactly at upper buffer
    assert signal(ema20=rows[-4][1].ema20) is None
    assert signal(is_warmed_up=False) is None


@pytest.mark.parametrize(
    "direction, reason",
    [(1, EntryReason.BASKET2_BULLISH_CONTINUATION), (-1, EntryReason.BASKET2_BEARISH_CONTINUATION)],
)
def test_continuation_and_trailing_window(direction, reason):
    rows = history(14, direction, 75, pullbacks=True)
    state = second(rows)
    intent = entry(rows, state)
    assert intent.entry_reason is reason
    assert (intent.lots, intent.quantity_per_leg) == (1, 75)
    assert intent.ce_contract.strike == intent.pe_contract.strike == 25000 + 100 * direction
    assert (intent.planned_risk_inr, intent.planned_target_inr) == (750, 1500)
    extreme = {"high" if direction == 1 else "low": rows[-1][0].close}
    for index in (0, 1):
        bar, s = rows[index]
        rows[index] = (replace(bar, **extreme), s)
        assert (entry(rows, state) is None) == (index == 1)


def test_cooldown_shutdown_budget_and_cutoff():
    rows = history(56, jump=75, pullbacks=True)
    assert entry(rows, second(rows, 14)) is None
    assert entry(rows, second(rows, 15, realized_pnl_inr=D(-750)))
    assert entry(rows, second(rows, realized_pnl_inr=D(-751))) is None
    assert entry(rows, second(rows, daily_target_hit=True, realized_pnl_inr=D(2249))) is None
    assert entry(rows, second(rows, daily_target_hit=True, realized_pnl_inr=D(2250)))
    assert entry(rows, second(rows, session_locked=True)) is None
    assert entry(rows, second(rows), account=replace(ACCOUNT, account_shutdown=True)) is None
    assert entry(rows, DailySessionState(DAY, baskets_entered=1)) is None
    assert entry(rows, DailySessionState(DAY, baskets_entered=2)) is None
    late = history(57, jump=75, pullbacks=True)
    assert entry(late, second(late)) is None


def test_second_basket_can_be_disabled_after_daily_target():
    rows = history(14, jump=75, pullbacks=True)
    state = second(rows, daily_target_hit=True, realized_pnl_inr=CFG.daily_profit_target_inr)
    assert entry(rows, state)
    assert entry(rows, state, config=replace(CFG, allow_second_after_target=False)) is None


@pytest.mark.parametrize("count, is_second", [(21, False), (56, True)])
def test_midday_spot_gap_in_lookback_blocks_entry(count, is_second):
    rows = history(count, jump=75 if is_second else 25, pullbacks=is_second)
    state = second(rows) if is_second else DailySessionState(DAY)
    assert entry(rows, state)

    # Keep the opening range and enough trailing observations, but lose one 5m slot.
    missing_index = -7 if is_second else -2
    del rows[missing_index]
    assert entry(rows, state) is None


def test_early_continuation_accepts_lookback_across_sessions():
    rows = history(10, jump=75, pullbacks=True, prior_bars=3)
    assert rows[2][0].session_date < rows[3][0].session_date == DAY
    intent = entry(rows, second(rows))
    assert intent.entry_reason is EntryReason.BASKET2_BULLISH_CONTINUATION


def test_percentage_budget_uses_signal_time_pair_without_resizing():
    rows = history(14, jump=75, pullbacks=True)
    cfg = replace(CFG, risk_mode=RiskMode.PREMIUM_PCT)

    def estimate(pair, quantity, now):
        assert (pair.strike, quantity, now) == (25100, 75, rows[-1][0].close_time)
        return D(10000)

    assert entry(rows, second(rows), config=cfg) is None
    for loss in (500, 501):
        intent = entry(
            rows, second(rows, realized_pnl_inr=D(-loss)), config=cfg, estimate_premium=estimate
        )
        if loss == 500:
            assert (intent.planned_risk_inr, intent.planned_target_inr) == (1000, 2000)
        else:
            assert intent is None


def test_continuation_requires_rising_strength_volatility_and_ema_separation():
    rows = history(14, jump=75, pullbacks=True)
    state = second(rows)
    lag = rows[-4][1]
    bar, current = rows[-1]
    for changes in (
        {"adx14": lag.adx14},
        {"atr14": lag.atr14},
        {"adx14": D("24.99")},
        {"ema50": current.ema20 - D("0.01")},
        {"ema20": lag.ema20},
    ):
        assert entry([*rows[:-1], (bar, replace(current, **changes))], state) is None


def test_frozen_range_supports_short_history_but_rejects_future_range():
    rows = history(21)
    now = rows[-1][0].close_time
    orb = opening_range([b for b, _ in rows], CFG, as_of=now)
    state = DailySessionState(DAY, opening_range=orb)
    assert entry(rows[-4:], state) == entry(rows)
    state.opening_range = replace(orb, frozen_at=now + timedelta(minutes=5))
    assert entry(rows, state) is None


def test_v2_fixed_risk_and_target_are_independent_for_first_entry():
    order = entry(history(), config=StrategyV2Config(CFG.starting_capital_inr))
    assert (order.lots, order.planned_risk_inr, order.planned_target_inr) == (2, 1000, 3000)


def test_v2_loss_allows_only_a_fresh_affordable_continuation():
    config = StrategyV2Config(CFG.starting_capital_inr)
    rows = history(14, jump=75, pullbacks=True)
    state = second(rows, realized_pnl_inr=D(-1000))
    order = entry(rows, state, config=config)
    assert (order.lots, order.planned_risk_inr, order.planned_target_inr) == (1, 500, 1000)
    assert entry(rows, second(rows, 14, realized_pnl_inr=D(-1000)), config=config) is None
    assert entry(rows, replace(state, realized_pnl_inr=D("-1000.01")), config=config) is None
    assert entry(rows, replace(state, session_locked=True), config=config) is None
    after_runner = second(rows, daily_target_hit=True, realized_pnl_inr=D(2500))
    assert entry(rows, after_runner, config=config) is None
    quiet = history(14, jump=0)
    assert entry(quiet, state, config=config) is None
