"""T11 settlement, risk and offline broker reconciliation."""

from dataclasses import replace
from decimal import Decimal as D

import pytest

from execution import FyersExecutor
from models import (
    AccountState,
    BasketNumber,
    DailySessionState,
    ExecutionMode,
    ExitReason,
    OrderSide,
    ShutdownReason,
)
from risk import RiskManager
from strategy.exits import evaluate_exit
from strategy.v2 import StrategyV2Config
from tests.execution.test_backtest import ENTRY, executor, snapshot
from tests.execution.test_fyers import CE, EXIT, PE, PRICES, Broker, enter
from tests.risk.helpers import DAY, FIRST, MINUTE, QUOTE, intent

CONFIG = StrategyV2Config(D(100000))
REDUCE = replace(EXIT, reason=ExitReason.DAILY_PROFIT_TARGET, lots=1, quantity_per_leg=75)


def split():
    broker = executor(CONFIG)
    original = broker.execute_entry(intent(), snapshot())
    decision = ENTRY + MINUTE
    assert (
        broker.risk.monitor(
            broker.state, as_of=decision, open_net_pnl_inr=D(3000), open_premium_pnl_inr=D(3400)
        )
        is ExitReason.DAILY_PROFIT_TARGET
    )
    assert broker.state.daily_target_hit
    order = evaluate_exit(
        original, CONFIG, as_of=decision, net_pnl_inr=D(3000), stop_pnl_inr=D(3400)
    )
    assert broker.execute_exit(order, snapshot(decision + MINUTE, D(63), D(61))) is None
    return broker


@pytest.mark.parametrize("delta", [D(-500), D(1000)])
def test_partial_cash_basis_and_final_close(delta):
    broker = split()
    state = broker.state
    account = broker.risk.account
    sale = state.partial_exit
    pos = state.open_basket
    original = sale.original
    assert state.baskets_entered == 1 and state.last_exit_time is None
    assert state.closed_baskets == [] and state.daily_target_hit
    assert pos.basket_id == original.basket_id and pos.basket_number is BasketNumber.FIRST
    assert pos.entry_fill_time == original.entry_fill_time
    assert pos.entry_decision_time == original.entry_decision_time
    assert pos.entry_cash_outflow_inr * 2 == original.entry_cash_outflow_inr
    for side in ("ce_fill", "pe_fill"):
        buy = getattr(original.entry_fill, side)
        retained = getattr(pos.entry_fill, side)
        sold = getattr(sale.fill, side)
        assert retained.contract == buy.contract == sold.contract
        assert retained.order_id == buy.order_id and retained.fill_time == buy.fill_time
        assert retained.charges + retained.charges == buy.charges
        assert retained.gross_value * 2 == buy.gross_value
        assert retained.lots == sold.lots == 1
    proceeds = sale.fill.total_gross_value - sale.fill.combined_charges.statutory_and_brokerage
    assert account.available_cash_inr == D(100000) - original.entry_cash_outflow_inr + proceeds
    assert state.realized_pnl_inr == sale.realized_pnl_inr == proceeds - pos.entry_cash_outflow_inr
    assert account.equity_inr == D(100000) + sale.realized_pnl_inr + sale.runner_baseline_inr
    assert state.remaining_risk_budget(CONFIG) == 0
    mark = sale.runner_baseline_inr + delta
    now = sale.fill.fill_time + MINUTE
    assert (
        broker.risk.monitor(
            state,
            as_of=now,
            open_net_pnl_inr=mark,
            open_premium_pnl_inr=sale.premium_pnl_inr + delta,
        )
        is None
    )
    assert account.equity_inr == D(100000) + state.realized_pnl_inr + mark
    assert account.equity_inr == account.available_cash_inr + pos.entry_cash_outflow_inr + mark
    order = evaluate_exit(
        pos,
        CONFIG,
        as_of=now,
        net_pnl_inr=mark,
        stop_pnl_inr=delta,
        runner_baseline_inr=sale.runner_baseline_inr,
    )
    end = now + MINUTE
    result = broker.execute_exit(order, snapshot(end, D(65), D(60)))
    assert result.partial_exit is sale and result.position is original
    assert state.closed_baskets == [result] and state.last_exit_time == end
    assert result.exit_fill.stream_id != sale.fill.stream_id
    assert state.realized_pnl_inr == result.net_pnl_inr
    assert account.equity_inr == account.available_cash_inr == D(100000) + result.net_pnl_inr
    assert state.partial_exit is state.open_basket is None
    assert not broker.risk.check_entry(
        state, intent(BasketNumber.SECOND), ce_price=QUOTE, pe_price=QUOTE
    ).allowed
    with pytest.raises(ValueError):
        replace(
            result,
            non_slippage_costs_inr=result.non_slippage_costs_inr + 1,
            net_pnl_inr=result.net_pnl_inr - 1,
        )


@pytest.mark.parametrize(
    "loss,elapsed,rejection",
    [
        ("1000", 15, None),
        ("1000.01", 15, "insufficient_risk_budget"),
        ("1000", 14, "reentry_timing"),
        ("1000", 240, "reentry_timing"),
    ],
)
def test_budget_at_fill_and_cutoff(loss, elapsed, rejection):
    broker = executor(CONFIG)
    state = DailySessionState(
        DAY, baskets_entered=1, last_exit_time=FIRST, realized_pnl_inr=-D(loss)
    )
    order = replace(intent(BasketNumber.SECOND), decision_time=FIRST + elapsed * MINUTE)
    check = broker.risk.check_entry(state, order, ce_price=QUOTE, pe_price=QUOTE)
    assert check.rejection == rejection
    assert (order.lots, check.planned_risk_inr, check.planned_target_inr) == (1, 500, 1000)


def test_invalid_sale_or_stale_reduction_is_rejected_before_settlement():
    broker = executor(CONFIG)
    pos = broker.execute_entry(intent(), snapshot())
    for order in (
        replace(REDUCE, reason=ExitReason.BASKET_STOP_LOSS),
        replace(REDUCE, quantity_per_leg=150),
        replace(REDUCE, lots=2, quantity_per_leg=150),
    ):
        with pytest.raises(ValueError):
            broker.execute_exit(
                replace(order, decision_time=ENTRY + MINUTE), snapshot(ENTRY + 2 * MINUTE)
            )
    assert broker.state.open_basket is pos
    broker = split()
    sale = broker.state.partial_exit
    with pytest.raises(ValueError):
        broker.execute_exit(
            replace(REDUCE, decision_time=sale.fill.fill_time),
            snapshot(sale.fill.fill_time + MINUTE),
        )
    assert broker.state.partial_exit is sale


def test_partial_contract_rejects_inconsistent_basis_prices_and_session():
    broker = split()
    sale = broker.state.partial_exit
    wrong_contract = replace(sale.fill.ce_fill.contract, contract_id="other")
    for changes in (
        dict(original=broker.state.open_basket),
        dict(decision_time=sale.original.entry_fill_time),
        dict(decision_time=sale.fill.fill_time + MINUTE),
        dict(fill=replace(sale.fill, is_complete=False)),
        dict(fill=replace(sale.fill, basket_id="other")),
        dict(fill=replace(sale.fill, ce_fill=replace(sale.fill.ce_fill, contract=wrong_contract))),
        dict(fill=sale.original.entry_fill),
        dict(realized_pnl_inr=sale.realized_pnl_inr + 1),
        dict(runner_baseline_inr=D("NaN")),
    ):
        with pytest.raises(ValueError):
            replace(sale, **changes)
    with pytest.raises(TypeError):
        replace(sale, runner_baseline_inr=1.0)
    with pytest.raises(ValueError):
        replace(broker.state, last_exit_time=sale.fill.fill_time)
    runner = broker.state.open_basket
    assert replace(broker.state) == broker.state
    with pytest.raises(ValueError):
        replace(broker.state, open_basket=replace(runner, entry_decision_time=FIRST + MINUTE))


def live():
    transport = Broker()
    risk = RiskManager(
        replace(CONFIG, execution_mode=ExecutionMode.LIVE), AccountState.initialize(D(100000))
    )
    broker = FyersExecutor(risk, DailySessionState(DAY), transport)
    assert enter(broker).fill.is_complete
    transport.changes = {"leg1": {"tradedPrice": "79.95"}}
    return broker, transport


def test_live_two_lots_to_one_to_flat_without_rebuy():
    broker, transport = live()
    reduced = broker.execute(REDUCE, **PRICES, stream_id="partial")
    assert reduced.fill.is_complete and reduced.closed is None
    assert reduced.fill.side is OrderSide.SELL and broker.state.partial_exit.fill == reduced.fill
    assert transport.net[CE] == transport.net[PE] == 75
    transport.changes = {leg: {"orderDateTime": "25-Mar-2025 10:02:02"} for leg in ("leg1", "leg2")}
    final = replace(EXIT, decision_time=FIRST + 2 * MINUTE, lots=1, quantity_per_leg=75)
    result = broker.execute(final, **PRICES, stream_id="final")
    assert result.closed.partial_exit.fill == reduced.fill
    assert transport.net == {"UNRELATED": 25, CE: 0, PE: 0}
    assert [
        [(leg["side"], leg["qty"]) for leg in payload["legs"].values()]
        for action, payload in transport.calls
        if action == "place"
    ] == [[(1, 150)] * 2, [(-1, 75)] * 2, [(-1, 75)] * 2]


@pytest.mark.parametrize("bad", ["missing", "reduced", "partial", "wrong_size", "residual"])
def test_live_reduction_halts_and_recovers_only_scoped_exposure(bad, monkeypatch):
    monkeypatch.setattr("execution.fyers.sleep", lambda _: None)
    broker, transport = live()
    if bad == "missing":
        transport.net[PE] = 0
    elif bad == "reduced":
        transport.net[CE] = transport.net[PE] = 75
    elif bad == "partial":
        transport.changes["leg2"] = {"status": 6, "filledQty": 0, "remainingQuantity": 75}
    elif bad == "wrong_size":
        transport.changes["leg2"] = {"filledQty": 50}
    else:
        place = transport.place_multileg_order

        def inconsistent(payload):
            ack = place(payload)
            transport.net[CE] = 150
            return ack

        transport.place_multileg_order = inconsistent
    result = broker.execute(REDUCE, **PRICES, stream_id="reduce")
    assert result.shutdown_required and not result.fill.is_complete
    assert broker.state.lock_reason is ShutdownReason.INCOMPLETE_FILL_RECONCILIATION
    assert broker.state.partial_exit is None and broker.state.realized_pnl_inr == 0
    assert transport.net == {"UNRELATED": 25, CE: 0, PE: 0}
    calls = [action for action, _ in transport.calls]
    assert calls.count("place") == (1 if bad in ("missing", "reduced") else 2)
    if bad == "partial":
        assert calls.index("cancel") < calls.index("flatten")
    assert broker.execute(REDUCE, **PRICES, stream_id="again").shutdown_required
    assert len(transport.calls) == len(calls)


def test_paper_keeps_the_original_entry_and_never_submits_to_transport():
    transport = Broker()
    config = replace(CONFIG, execution_mode=ExecutionMode.PAPER)
    broker = FyersExecutor(
        RiskManager(config, AccountState.initialize(D(100000))), DailySessionState(DAY), transport
    )
    original = enter(broker).fill
    reduced = broker.execute(REDUCE, ce_price=D(80), pe_price=D(10), stream_id="reduce")
    assert reduced.closed is None and reduced.fill.is_complete
    assert broker.state.partial_exit.original.entry_fill == original
    final = replace(EXIT, decision_time=FIRST + 2 * MINUTE, lots=1, quantity_per_leg=75)
    result = broker.execute(final, ce_price=D(70), pe_price=D(10), stream_id="final")
    assert result.closed.partial_exit.fill == reduced.fill
    assert broker.state.realized_pnl_inr == result.closed.net_pnl_inr
    assert transport.calls == []


def test_v2_daily_loss_only_latches_on_raw_loss_but_equity_is_net():
    broker = executor(CONFIG)
    broker.execute_entry(intent(), snapshot())
    risk, state = broker.risk, broker.state
    assert (
        risk.monitor(
            state,
            as_of=ENTRY + MINUTE,
            open_net_pnl_inr=D(-1800),
            open_premium_pnl_inr=D("-1499.99"),
        )
        is None
    )
    assert risk.account.equity_inr == D(98200) and not state.session_locked
    assert (
        risk.monitor(
            state,
            as_of=ENTRY + 2 * MINUTE,
            open_net_pnl_inr=D(-1801),
            open_premium_pnl_inr=D("-1500"),
        )
        is ExitReason.DAILY_LOSS_LIMIT
    )
    assert state.session_locked
