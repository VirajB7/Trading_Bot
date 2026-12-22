"""Synthetic T11 replay through real signals, risk, costs and settlement."""

from dataclasses import replace
from decimal import Decimal as D

import pytest

from data.series import MINUTE
from models import BasketNumber, ExitReason, RiskMode, ShutdownReason
from strategy.v2 import StrategyV2Config
from tests.engine.test_replay import CONFIG, DAY, at, pair, replay
from tests.engine.test_replay import rows as rows

V2 = StrategyV2Config(D(100000))


def reconcile(result):
    (state,) = result.sessions
    assert state.open_basket is state.partial_exit is None
    assert len(result.baskets) == state.baskets_entered
    report = result.report()
    assert D(report["net_pnl"]) == state.realized_pnl_inr == result.metrics().net_pnl
    expected = result.config.starting_capital_inr + state.realized_pnl_inr
    assert result.account.equity_inr == result.account.available_cash_inr == expected
    assert D(report["equity_inr"]) == D(report["available_cash_inr"]) == expected
    assert result.curve()[-1].equity == expected
    return report


@pytest.mark.parametrize(
    "price,reason",
    [
        (57, ExitReason.BASKET_STOP_LOSS),
        (68, ExitReason.BASKET_TAKE_PROFIT),
    ],
)
def test_one_basket_two_sales_and_six_fees(rows, price, reason):
    pair(rows, 25000, at(9, 36), [(50, 62), 62, 61, price, price, price])
    pair(rows, 25100, at(10, 1), [50, 60, 60, 60])
    result = replay(rows, replace(V2, backtest_round_trip_inr=None))
    report = reconcile(result)
    (trade,) = result.baskets
    sale = trade.partial_exit
    assert sale.original == trade.position and trade.position.lots == 2
    assert sale.decision_time == at(9, 37) and sale.fill.fill_time == at(9, 38)
    assert result.marks[0].pnl > 3000
    assert sale.runner_baseline_inr * 2 == result.marks[2].pnl != result.marks[0].pnl
    assert trade.exit_reason is reason and trade.exit_decision_time == at(9, 40)
    assert trade.exit_fill.fill_time == at(9, 41)
    assert result.sessions[0].daily_target_hit and not result.skipped
    assert sum(m.settled for m in result.marks) == 1
    assert report["trades"][0]["partial_exit"]["lots"] == 1
    assert report["trades"][0]["exit_lots"] == 1
    assert [e["event"] for e in report["sessions"][0]["options_at_events"]] == [
        "entry",
        "partial",
        "exit",
    ]
    entry = trade.position.entry_fill
    fees = entry.combined_charges + sale.fill.combined_charges + trade.exit_fill.combined_charges
    assert fees.brokerage == 120
    assert trade.non_slippage_costs_inr == fees.statutory_and_brokerage
    assert trade.total_slippage_inr == fees.slippage
    raw = D(75) * (2 * 61 + 2 * price - 4 * 50)
    assert trade.net_pnl_inr == raw - fees.total_with_slippage
    assert result.metrics(BasketNumber.SECOND).trades == 0
    assert report["trades"][0]["entry_audit"]["planned_risk"] == "1000"


@pytest.mark.parametrize("settled,allowed", [(47, True), (46, False)])
def test_loss_reentry_uses_actual_settlement_and_fresh_signal(rows, settled, allowed):
    pair(rows, 25000, at(9, 36), [(50, 46), 46, settled])
    pair(rows, 25100, at(10, 1), [50, 58, 58, 58])
    result = replay(rows, V2)
    reconcile(result)
    first = result.baskets[0]
    assert first.exit_reason is ExitReason.BASKET_STOP_LOSS
    assert first.exit_fill.ce_fill.lots == first.exit_fill.pe_fill.lots == 2
    assert not result.sessions[0].daily_target_hit
    assert first.non_slippage_costs_inr == 150
    assert first.premium_pnl_inr == 300 * (settled - 50)
    assert first.net_pnl_inr < -1000
    if allowed:
        assert result.baskets[1].non_slippage_costs_inr == 150
        second = result.baskets[1].position
        assert second.entry_decision_time == at(10, 0) >= first.exit_fill.fill_time + 15 * MINUTE
        assert second.ce_contract.strike == 25100
        assert (second.lots, second.planned_risk_inr, second.planned_target_inr) == (1, 500, 1000)
    else:
        assert len(result.baskets) == 1
        assert result.skipped[0].reason == "insufficient_risk_budget"


@pytest.mark.parametrize("trigger", [at(14, 58), at(14, 59)])
def test_target_at_square_off_boundary(rows, trigger):
    start = at(9, 36)
    prices = [50] * ((trigger - start) // MINUTE - 1) + [(50, 62), 62, 62, 62]
    pair(rows, 25000, start, prices)
    result = replay(rows, V2)
    reconcile(result)
    (trade,) = result.baskets
    assert trade.exit_reason is ExitReason.EOD_SQUARE_OFF
    assert trade.exit_decision_time == at(14, 59) and trade.exit_fill.fill_time == at(15, 0)
    if trigger == at(14, 58):
        assert trade.partial_exit.fill.fill_time == at(14, 59)
        assert trade.exit_fill.ce_fill.lots == trade.exit_fill.pe_fill.lots == 1
    else:
        assert trade.partial_exit is None and trade.exit_fill.ce_fill.lots == 2


@pytest.mark.parametrize("missing", [1, 2, 3, 4, 5])
def test_missing_pe_preserves_only_settled_sales(rows, missing):
    pair(rows, 25000, at(9, 36), [(50, 62), 62, 61, 68, 68, 68])
    rows[DAY, "25000PE"].pop(missing)
    result = replay(rows, V2)
    report = reconcile(result)
    (trade,) = result.baskets
    assert not trade.data_valid and trade.exit_fill is None
    assert trade.exit_reason is ExitReason.MISSING_DATA_INVALIDATION
    assert result.sessions[0].session_locked
    assert report["trades"] == [] and report["invalidated"] == 1
    assert D(report["expectancy"]) == 0 and result.metrics().trades == 0
    if missing < 3:
        assert trade.partial_exit is None and trade.net_pnl_inr == 0
    else:
        sale = trade.partial_exit
        assert sale.realized_pnl_inr == trade.net_pnl_inr > 0
        assert D(report["invalid_baskets"][0]["settled_net_pnl"]) == sale.realized_pnl_inr
        costs = sale.original.entry_fill.combined_charges.half() + sale.fill.combined_charges
        assert costs.statutory_and_brokerage == 75 and costs.slippage == trade.total_slippage_inr
        assert costs.statutory_and_brokerage == trade.non_slippage_costs_inr


@pytest.mark.parametrize(
    "price,reason",
    [
        (49, ExitReason.POST_TARGET_PROFIT_FLOOR),
        (28, ExitReason.DAILY_LOSS_LIMIT),
        (90, ExitReason.ACCOUNT_DRAWDOWN),
    ],
)
def test_runner_hard_limits_override_delta(rows, price, reason):
    # A large initial expansion creates a high-water mark for the drawdown case.
    peak = 200 if reason is ExitReason.ACCOUNT_DRAWDOWN else 62
    pair(rows, 25000, at(9, 36), [(50, peak), peak, peak, price, price, price])
    capital = D(16000) if reason is ExitReason.ACCOUNT_DRAWDOWN else D(100000)
    result = replay(rows, replace(V2, starting_capital_inr=capital))
    reconcile(result)
    (trade,) = result.baskets
    assert trade.partial_exit and trade.exit_reason is reason
    if reason is ExitReason.ACCOUNT_DRAWDOWN:
        assert result.account.shutdown_reason is ShutdownReason.ACCOUNT_DRAWDOWN
    else:
        assert result.sessions[0].session_locked


@pytest.mark.parametrize(
    "dip,split,reason",
    [
        (55, 61, ExitReason.BASKET_TAKE_PROFIT),
        (61, 55, ExitReason.POST_TARGET_PROFIT_FLOOR),
        (44, 61, ExitReason.DAILY_LOSS_LIMIT),
    ],
)
def test_transit_defers_only_floor_and_rechecks_at_split(rows, dip, split, reason):
    pair(rows, 25000, at(9, 36), [(50, 62), dip, split, 69, 69, 69])
    result = replay(rows, V2)
    reconcile(result)
    (trade,) = result.baskets
    assert trade.partial_exit and trade.exit_reason is reason
    if reason is not ExitReason.BASKET_TAKE_PROFIT:
        assert trade.exit_decision_time == at(9, 38)
        assert trade.exit_fill.fill_time == at(9, 39)


def test_v1_unchanged_and_percentage_is_v1_only(rows):
    with pytest.raises(ValueError, match="fixed_inr"):
        replace(V2, risk_mode=RiskMode.PREMIUM_PCT)
    pair(rows, 25000, at(9, 34), [40, 40, (40, 56), 56, 56])
    for mode in RiskMode:
        result = replay(rows, replace(CONFIG, risk_mode=mode))
        (trade,) = result.baskets
        assert trade.partial_exit is None and trade.exit_fill.ce_fill.lots == 2
        assert trade.exit_reason is ExitReason.DAILY_PROFIT_TARGET
        assert "partial_exit" not in result.report()["trades"][0]


def test_raw_stop_ignores_fees_and_models_delay_and_slippage_separately(rows):
    # -900 raw with >1,000 net loss must hold. -1,200 triggers one minute later.
    pair(rows, 25000, at(9, 36), [(50, 47), 46, 46, 47])
    result = replay(rows, V2)
    report = reconcile(result)
    (trade,) = result.baskets
    assert result.marks[0].pnl < -1000 and result.marks[0].stop_pnl == -900
    assert trade.exit_decision_time == at(9, 38) and trade.exit_fill.fill_time == at(9, 39)
    assert D(report["trades"][0]["stop_pnl_at_decision"]) == -1200
    assert trade.premium_pnl_inr == -900 and trade.total_slippage_inr > 0
    assert trade.net_pnl_inr == -900 - 150 - trade.total_slippage_inr


def test_runner_stop_from_split_reference_and_single_flat_fee(rows):
    pair(rows, 25000, at(9, 36), [(50, 62), 62, 61, 58, 57, 57, 57])
    result = replay(rows, V2)
    report = reconcile(result)
    (trade,) = result.baskets
    assert trade.exit_decision_time == at(9, 41)
    assert trade.partial_exit.premium_pnl_inr == 1650
    assert D(report["trades"][0]["stop_pnl_at_decision"]) == -600
    assert trade.non_slippage_costs_inr == 150
    assert trade.premium_pnl_inr == 2700
    assert trade.net_pnl_inr == 2700 - 150 - trade.total_slippage_inr
