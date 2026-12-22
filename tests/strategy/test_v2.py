"""V2 decisions on synchronized marks after fees and slippage."""

from dataclasses import replace
from decimal import Decimal as D

import pytest

from models import BasketNumber, ExitReason, OpenBasketPosition, OrderSide
from strategy.v2 import StrategyV2Config, evaluate_v2_exit
from tests.risk.helpers import FIRST, MINUTE
from tests.risk.helpers import position as sample_position

CONFIG = StrategyV2Config(D(100000))
NOW = FIRST + 5 * MINUTE


def position(number: BasketNumber = BasketNumber.FIRST) -> OpenBasketPosition:
    pos = sample_position(number)
    first = number is BasketNumber.FIRST
    return replace(
        pos,
        planned_risk_inr=D(1000 if first else 500),
        planned_target_inr=D(3000 if first else 1000),
        max_holding_deadline=pos.entry_fill_time + CONFIG.max_holding_minutes * MINUTE,
    )


def runner() -> OpenBasketPosition:
    original = position()

    def half(leg):
        return replace(
            leg,
            lots=1,
            quantity=leg.contract.lot_size,
            charges=type(leg.charges)(**{k: v / 2 for k, v in vars(leg.charges).items()}),
        )

    return replace(
        original,
        lots=1,
        quantity_per_leg=original.ce_contract.lot_size,
        entry_fill=replace(
            original.entry_fill,
            ce_fill=half(original.entry_fill.ce_fill),
            pe_fill=half(original.entry_fill.pe_fill),
        ),
        entry_cash_outflow_inr=original.entry_cash_outflow_inr / 2,
        planned_risk_inr=D(500),
        planned_target_inr=D(1000),
    )


@pytest.mark.parametrize(
    "pnl,reason,lots",
    [
        ("-1400", ExitReason.BASKET_STOP_LOSS, 2),
        ("-1000", ExitReason.BASKET_STOP_LOSS, 2),
        ("-999.99", None, None),
        ("2000", None, None),
        ("2999.99", None, None),
        ("3000", ExitReason.DAILY_PROFIT_TARGET, 1),
        ("3250", ExitReason.DAILY_PROFIT_TARGET, 1),
    ],
)
def test_two_lot_decision(pnl, reason, lots):
    pos = position()
    order = evaluate_v2_exit(pos, CONFIG, as_of=NOW, net_pnl_inr=D(pnl), stop_pnl_inr=D(pnl))
    if reason is None:
        assert order is None
        return
    assert order.reason is reason and order.side is OrderSide.SELL
    assert order.decision_time == NOW and order.basket_id == pos.basket_id
    assert (order.lots, order.quantity_per_leg) == (lots, lots * pos.ce_contract.lot_size)
    assert order.ce_contract_id == pos.ce_contract.contract_id
    assert order.pe_contract_id == pos.pe_contract.contract_id


@pytest.mark.parametrize(
    "delta,reason",
    [
        ("-500", ExitReason.BASKET_STOP_LOSS),
        ("-499.99", None),
        ("0", None),
        ("999.99", None),
        ("1000", ExitReason.BASKET_TAKE_PROFIT),
    ],
)
def test_runner_uses_change_since_partial_fill(delta, reason):
    # One original lot remains. The liquidation mark at the split can differ
    # from ₹1,500 because prices moved during the delay and each sale costs fees.
    pos = runner()
    baseline = D("1625.35")
    order = evaluate_v2_exit(
        pos,
        CONFIG,
        as_of=NOW,
        net_pnl_inr=baseline + D(delta),
        stop_pnl_inr=D(delta),
        runner_baseline_inr=baseline,
    )
    if reason is None:
        assert order is None
    else:
        assert order.reason is reason
        assert (order.lots, order.quantity_per_leg) == (1, 75)


@pytest.mark.parametrize(
    "pnl,reason",
    [(None, ExitReason.MISSING_DATA_INVALIDATION), (D(3000), ExitReason.EOD_SQUARE_OFF)],
)
def test_end_of_day_never_leaves_a_lot_open(pnl, reason):
    order = evaluate_v2_exit(
        position(), CONFIG, as_of=FIRST.replace(hour=14, minute=59), net_pnl_inr=pnl
    )
    assert order.reason is reason and order.lots == 2


@pytest.mark.parametrize("pnl", [D("-500"), D("1000")])
def test_fresh_one_lot_entry_uses_its_own_pnl(pnl):
    pos = position(BasketNumber.SECOND)
    order = evaluate_v2_exit(
        pos, CONFIG, as_of=pos.entry_fill_time + MINUTE, net_pnl_inr=pnl, stop_pnl_inr=pnl
    )
    assert order.lots == 1 and order.quantity_per_leg == 75
    assert order.reason is (
        ExitReason.BASKET_STOP_LOSS if pnl < 0 else ExitReason.BASKET_TAKE_PROFIT
    )


def test_missing_runner_baseline_cannot_be_treated_as_fresh_entry():
    pos = runner()
    with pytest.raises(ValueError, match="baseline"):
        evaluate_v2_exit(pos, CONFIG, as_of=pos.entry_fill_time + MINUTE, net_pnl_inr=D(1500))


def test_no_lookahead_or_float_marks():
    pos = position()
    with pytest.raises(ValueError):
        evaluate_v2_exit(pos, CONFIG, as_of=pos.entry_fill_time, net_pnl_inr=D(3000))
    with pytest.raises(TypeError):
        evaluate_v2_exit(pos, CONFIG, as_of=NOW, net_pnl_inr=3000.0)


@pytest.mark.parametrize(
    "pos,net,raw,baseline",
    [
        (position(), "-1002.90", "-611", None),
        (position(BasketNumber.SECOND), "-521.40", "-286", None),
        (runner(), "999", "-499.99", D(1500)),
        (position(), "2999", "3300", None),
    ],
)
def test_costs_do_not_trigger_a_stop_and_raw_gains_do_not_trigger_profit(pos, net, raw, baseline):
    assert (
        evaluate_v2_exit(
            pos,
            CONFIG,
            as_of=pos.entry_fill_time + MINUTE,
            net_pnl_inr=D(net),
            stop_pnl_inr=D(raw),
            runner_baseline_inr=baseline,
        )
        is None
    )


def test_net_mark_alone_is_never_used_as_v2_stop_basis():
    with pytest.raises(TypeError, match="stop_pnl_inr"):
        evaluate_v2_exit(position(), CONFIG, as_of=NOW, net_pnl_inr=D(-1100))
