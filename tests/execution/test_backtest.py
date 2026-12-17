"""T8 simulated execution against real T7 costs and session state."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D

import pytest

from execution import BacktestExecutor
from models import (
    AccountState,
    Candle,
    DailySessionState,
    ExitReason,
    OrderSide,
    RiskMode,
    SynchronizedMinuteBar,
    Timeframe,
)
from risk import RiskManager, leg_charges
from strategy.exits import evaluate_exit
from tests.risk.helpers import CONFIG, DAY, FIRST, MINUTE, QUOTE, intent

ENTRY = FIRST + MINUTE
EOD = FIRST.replace(hour=15, minute=14)


def executor(config=CONFIG):
    account = AccountState.initialize(config.starting_capital_inr)
    return BacktestExecutor(RiskManager(config, account), DailySessionState(DAY))


def snapshot(when=ENTRY, ce=QUOTE, pe=QUOTE):
    def bar(symbol, price):
        if price is None:
            return None
        return Candle(symbol, Timeframe.M1, when, price, price + 100, D(0), price + 50)

    return SynchronizedMinuteBar(when, ce=bar("NIFTY-CE", ce), pe=bar("NIFTY-PE", pe))


def test_round_trip_uses_opens_and_four_fees_with_single_slippage():
    broker = executor()
    account = broker.risk.account
    position = broker.execute_entry(intent(), snapshot())
    assert position.entry_fill_time == ENTRY
    assert position.max_holding_deadline == ENTRY + 60 * MINUTE
    assert position.entry_fill.ce_fill.reference_price == QUOTE
    assert position.entry_fill.ce_fill.fill_price == D("50")
    buy = leg_charges(CONFIG, DAY, OrderSide.BUY, D(7500))
    assert position.entry_cash_outflow_inr == 15000 + 2 * buy.statutory_and_brokerage
    assert account.available_cash_inr == D(100000) - position.entry_cash_outflow_inr
    exit_order = evaluate_exit(position, CONFIG, as_of=EOD, net_pnl_inr=D(0))
    assert exit_order.reason is ExitReason.EOD_SQUARE_OFF
    result = broker.execute_exit(exit_order, snapshot(EOD + MINUTE, D("52.15"), D("48.15")))
    assert result.data_valid
    assert result.exit_fill.fill_time == FIRST.replace(hour=15, minute=15)
    assert result.exit_fill.ce_fill.reference_price == D("52.15")
    assert result.exit_fill.ce_fill.fill_price == D("52")
    assert result.exit_fill.pe_fill.fill_price == D("48")
    assert result.total_slippage_inr == D("0.15") * 4 * 150
    sell_ce = leg_charges(CONFIG, DAY, OrderSide.SELL, D(7800))
    sell_pe = leg_charges(CONFIG, DAY, OrderSide.SELL, D(7200))
    costs = buy + buy + sell_ce + sell_pe
    assert costs.brokerage == D(80)
    assert result.non_slippage_costs_inr == costs.statutory_and_brokerage
    assert result.gross_execution_pnl_inr == 0
    assert result.net_pnl_inr == -costs.statutory_and_brokerage
    assert account.available_cash_inr == account.equity_inr == 100000 + result.net_pnl_inr
    assert broker.state.realized_pnl_inr == result.net_pnl_inr
    assert broker.state.open_basket is None
    assert broker.state.last_exit_time == result.exit_fill.fill_time


@pytest.mark.parametrize("offset", [-1, 0, 2])
def test_wrong_minute_never_fills_or_mutates_state(offset):
    broker = executor()
    with pytest.raises(ValueError, match="following minute"):
        broker.execute_entry(intent(), snapshot(FIRST + offset * MINUTE))
    assert broker.state.baskets_entered == 0
    position = broker.execute_entry(intent(), snapshot())
    order = evaluate_exit(position, CONFIG, as_of=EOD, net_pnl_inr=D(0))
    with pytest.raises(ValueError, match="following minute"):
        broker.execute_exit(order, snapshot(EOD + offset * MINUTE))
    assert broker.state.open_basket is position
    assert not broker.state.closed_baskets


@pytest.mark.parametrize("bar", [None, snapshot(ce=None), snapshot(pe=None)])
def test_incomplete_entry_is_skipped(bar):
    broker = executor()
    assert broker.execute_entry(intent(), bar) is None
    assert broker.last_rejection == "missing_leg_data"
    assert broker.state == DailySessionState(DAY)
    assert broker.risk.account.available_cash_inr == 100000


@pytest.mark.parametrize("missing", ["ce", "pe", "minute", "prior_mark"])
def test_invalidation_does_not_invent_exit_or_realize_pnl(missing):
    broker = executor()
    position = broker.execute_entry(intent(), snapshot())
    pnl = None if missing == "prior_mark" else D(-2000)
    order = evaluate_exit(position, CONFIG, as_of=ENTRY + MINUTE, net_pnl_inr=pnl)
    bar = snapshot(order.decision_time + MINUTE)
    if missing in ("ce", "pe"):
        bar = replace(bar, **{missing: None})
    result = broker.execute_exit(order, None if missing == "minute" else bar)
    assert not result.data_valid and result.invalidation_reason
    assert result.exit_reason is ExitReason.MISSING_DATA_INVALIDATION
    assert result.exit_fill is None
    assert broker.state.closed_baskets == [result]
    assert broker.state.session_locked and broker.state.open_basket is None
    assert broker.state.realized_pnl_inr == 0
    assert broker.risk.account.available_cash_inr == 100000


def test_contract_substitution_and_wrong_exit_size_refused():
    broker = executor()
    bad = replace(snapshot(), ce=replace(snapshot().ce, symbol="rolling-ATM"))
    with pytest.raises(ValueError, match="frozen"):
        broker.execute_entry(intent(), bad)
    position = broker.execute_entry(intent(), snapshot())
    order = evaluate_exit(position, CONFIG, as_of=EOD, net_pnl_inr=D(0))
    bar = snapshot(EOD + MINUTE)
    with pytest.raises(ValueError, match="frozen"):
        broker.execute_exit(replace(order, lots=1, quantity_per_leg=75), bar)
    with pytest.raises(ValueError, match="frozen"):
        broker.execute_exit(order, replace(bar, pe=replace(bar.pe, symbol="rolling-ATM")))
    assert broker.state.open_basket is position


def test_entry_risk_checks_use_fill_open_and_do_not_resize():
    broker = executor(replace(CONFIG, starting_capital_inr=D(15000)))
    assert broker.execute_entry(intent(), snapshot()) is None
    assert broker.last_rejection == "insufficient_cash"
    assert not broker.state.baskets_entered
    broker = executor(replace(CONFIG, risk_mode=RiskMode.PREMIUM_PCT))
    assert broker.execute_entry(intent(), snapshot(ce=D(51))) is None
    assert broker.last_rejection == "insufficient_risk_budget"
    assert not broker.state.baskets_entered


def test_stress_and_percentage_mode_apply_to_actual_fills():
    broker = executor(replace(CONFIG, slippage_multiplier=D(2), risk_mode=RiskMode.PREMIUM_PCT))
    position = broker.execute_entry(intent(), snapshot(ce=D(10), pe=D(40)))
    assert position.entry_fill.ce_fill.fill_price == D("10.10")
    assert position.entry_fill.pe_fill.fill_price == D("40.20")
    assert position.planned_risk_inr == D("754.50")
    assert position.planned_target_inr == D("1509")


@pytest.mark.parametrize(("day", "rate"), [(31, "0.0010"), (1, "0.0015")])
def test_exit_stt_uses_fill_session_across_april_2026_change(day, rate):
    decision = FIRST.replace(year=2026, month=3 if day == 31 else 4, day=day)
    session = decision.date()
    original = intent()
    order = replace(
        original,
        decision_time=decision,
        ce_contract=replace(
            original.ce_contract, effective_date=session, expiry=session + timedelta(days=7)
        ),
        pe_contract=replace(
            original.pe_contract, effective_date=session, expiry=session + timedelta(days=7)
        ),
    )
    broker = BacktestExecutor(
        RiskManager(CONFIG, AccountState.initialize(D(100000))), DailySessionState(session)
    )
    position = broker.execute_entry(order, snapshot(decision + MINUTE))
    exit_order = evaluate_exit(position, CONFIG, as_of=decision + 2 * MINUTE, net_pnl_inr=D(-1500))
    result = broker.execute_exit(exit_order, snapshot(decision + 3 * MINUTE))
    assert result.exit_fill.combined_charges.stt == result.exit_fill.total_gross_value * D(rate)
