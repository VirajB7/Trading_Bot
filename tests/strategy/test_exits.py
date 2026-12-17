"""Pure liquidation checks against a reconciled, frozen two-leg position."""

from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal as D

import pytest

from models import (
    IST,
    BasketFill,
    BasketNumber,
    CostBreakdown,
    EntryReason,
    ExitReason,
    LegFill,
    OpenBasketPosition,
    OptionContract,
    OptionType,
    OrderSide,
    RiskMode,
    StrategyConfig,
)
from strategy.exits import evaluate_exit, with_three_pm_exit


def position(number, fill_time, risk, target):
    lots = 2 if number is BasketNumber.FIRST else 1
    quantity = lots * 75

    def leg(right):
        contract = OptionContract(
            f"original-{right.value}",
            "NIFTY",
            date(2026, 12, 23),
            D(25000),
            right,
            75,
            D("0.05"),
            fill_time.date(),
        )
        return LegFill(
            contract,
            OrderSide.BUY,
            lots,
            quantity,
            D("79.80"),
            D(80),
            D("0.20"),
            CostBreakdown(brokerage=D(20), slippage=D("0.20") * quantity),
            fill_time,
            right.value,
            "stream",
        )

    ce, pe = leg(OptionType.CE), leg(OptionType.PE)
    fill = BasketFill("basket", "stream", OrderSide.BUY, ce, pe, True)
    reason = (
        EntryReason.BASKET1_BULLISH_EXPANSION
        if number is BasketNumber.FIRST
        else EntryReason.BASKET2_BEARISH_CONTINUATION
    )
    return OpenBasketPosition(
        "basket",
        number,
        ce.contract,
        pe.contract,
        lots,
        quantity,
        reason,
        fill_time - timedelta(minutes=1),
        fill,
        D(risk),
        D(target),
        fill_time + timedelta(minutes=60),
        fill.total_gross_value + D(40),
    )


FILL = datetime(2026, 12, 18, 10, 1, tzinfo=IST)
CFG = StrategyConfig(D(100000))


@pytest.mark.parametrize(
    "number,mode,risk,target",
    [
        (BasketNumber.FIRST, RiskMode.FIXED_INR, 1500, 3000),
        (BasketNumber.SECOND, RiskMode.FIXED_INR, 750, 1500),
        (BasketNumber.SECOND, RiskMode.PREMIUM_PCT, 1200, 2400),
    ],
)
def test_inclusive_net_limits_and_frozen_pair(number, mode, risk, target):
    config = StrategyConfig(D(100000), risk_mode=mode)
    pos = position(number, FILL, risk, target)
    now = FILL + timedelta(minutes=1)
    for pnl in (-D(risk) + D("0.01"), D(target) - D("0.01")):
        assert evaluate_exit(pos, config, as_of=now, net_pnl_inr=pnl) is None
    for pnl, reason in (
        (-D(risk), ExitReason.BASKET_STOP_LOSS),
        (D(target), ExitReason.BASKET_TAKE_PROFIT),
    ):
        intent = evaluate_exit(pos, config, as_of=now, net_pnl_inr=pnl)
        assert intent.reason is reason
        assert intent.side is OrderSide.SELL
        assert (intent.ce_contract_id, intent.pe_contract_id) == ("original-CE", "original-PE")
        assert (intent.lots, intent.quantity_per_leg) == (pos.lots, pos.quantity_per_leg)
        assert (intent.basket_id, intent.decision_time) == ("basket", now)


def test_holding_clock_from_fill_and_missing_data():
    pos = position(BasketNumber.FIRST, FILL, 1500, 3000)
    with pytest.raises(ValueError):
        evaluate_exit(pos, CFG, as_of=FILL, net_pnl_inr=D(3000))
    before = FILL + timedelta(minutes=59)
    assert evaluate_exit(pos, CFG, as_of=before, net_pnl_inr=D(0)) is None
    invalid = evaluate_exit(pos, CFG, as_of=before, net_pnl_inr=None)
    assert invalid.reason is ExitReason.MISSING_DATA_INVALIDATION
    timed = evaluate_exit(pos, CFG, as_of=FILL + timedelta(minutes=60), net_pnl_inr=D(0))
    assert timed.reason is ExitReason.MAX_HOLDING_TIME


def test_eod_triggers_one_minute_before_execution():
    pos = position(BasketNumber.SECOND, FILL.replace(hour=15), 750, 1500)
    now = FILL.replace(hour=15, minute=14)
    assert evaluate_exit(pos, CFG, as_of=now - timedelta(minutes=1), net_pnl_inr=D(0)) is None
    intent = evaluate_exit(pos, CFG, as_of=now, net_pnl_inr=D(0))
    assert intent.reason is ExitReason.EOD_SQUARE_OFF
    assert intent.decision_time == now


@pytest.mark.parametrize(
    ("pnl", "reason"),
    [
        (None, ExitReason.MISSING_DATA_INVALIDATION),
        (D(-750), ExitReason.EOD_SQUARE_OFF),
        (D(1500), ExitReason.EOD_SQUARE_OFF),
    ],
)
def test_exit_priority_at_eod_and_holding_deadline(pnl, reason):
    now = FILL.replace(hour=15, minute=14)
    pos = position(BasketNumber.SECOND, now - timedelta(minutes=60), 750, 1500)
    assert now == pos.max_holding_deadline
    intent = evaluate_exit(pos, CFG, as_of=now, net_pnl_inr=pnl)
    assert (intent.reason, intent.decision_time) == (reason, now)


@pytest.mark.parametrize(
    ("pnl", "reason"),
    [
        (None, ExitReason.MISSING_DATA_INVALIDATION),
        (D(-1500), ExitReason.MAX_HOLDING_TIME),
        (D(3000), ExitReason.MAX_HOLDING_TIME),
    ],
)
def test_exit_priority_at_holding_deadline_before_eod(pnl, reason):
    pos = position(BasketNumber.FIRST, FILL, 1500, 3000)
    now = FILL + timedelta(minutes=60)
    intent = evaluate_exit(pos, CFG, as_of=now, net_pnl_inr=pnl)
    assert (intent.reason, intent.decision_time) == (reason, now)


@pytest.mark.parametrize(
    "number,risk,target", [(BasketNumber.FIRST, 1500, 3000), (BasketNumber.SECOND, 750, 1500)]
)
def test_three_pm_exit_keeps_limits_after_one_hour(number, risk, target):
    config = with_three_pm_exit(CFG)
    pos = replace(
        position(number, FILL, risk, target),
        max_holding_deadline=FILL + timedelta(minutes=config.max_holding_minutes),
    )
    trigger = FILL.replace(hour=14, minute=59)
    for now in (FILL + timedelta(hours=1), trigger - timedelta(minutes=1)):
        assert evaluate_exit(pos, config, as_of=now, net_pnl_inr=D(0)) is None
        for pnl, reason in (
            (-risk, ExitReason.BASKET_STOP_LOSS),
            (target, ExitReason.BASKET_TAKE_PROFIT),
        ):
            assert evaluate_exit(pos, config, as_of=now, net_pnl_inr=D(pnl)).reason is reason
    exit_order = evaluate_exit(pos, config, as_of=trigger, net_pnl_inr=D(0))
    assert exit_order.reason is ExitReason.EOD_SQUARE_OFF
    assert (
        (exit_order.decision_time + timedelta(minutes=1)).time()
        == config.square_off_time
        == time(15)
    )
