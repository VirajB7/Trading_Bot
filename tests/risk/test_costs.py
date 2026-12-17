from dataclasses import replace
from datetime import date
from decimal import Decimal as D

import pytest

from models import Candle, OrderSide, SynchronizedMinuteBar, Timeframe
from risk import (
    estimate_leg,
    estimate_net_liquidation_pnl,
    leg_charges,
    round_order_price,
    slippage_per_unit,
)
from tests.risk.helpers import CONFIG, DAY, FIRST, MINUTE, position

BUY, SELL = OrderSide.BUY, OrderSide.SELL


@pytest.mark.parametrize(
    "day,exchange,ipft,stt",
    [
        ("2023-04-01", "5000", "50", "6250"),
        ("2024-03-31", "5000", "50", "6250"),
        ("2024-04-01", "4950", "50", "6250"),
        ("2024-09-30", "4950", "50", "6250"),
        ("2024-10-01", "3503", "50", "10000"),
        ("2026-02-28", "3503", "50", "10000"),
        ("2026-03-01", "3552.99", "0.01", "10000"),
        ("2026-03-31", "3552.99", "0.01", "10000"),
        ("2026-04-01", "3552.99", "0.01", "15000"),
        ("2026-12-18", "3552.99", "0.01", "15000"),
    ],
)
@pytest.mark.parametrize("side", [BUY, SELL])
def test_one_crore_executed_premium(day, exchange, ipft, stt, side):
    fees = leg_charges(CONFIG, date.fromisoformat(day), side, D(10000000), slippage_inr=D(50))
    assert fees.brokerage == 20
    assert fees.exchange_charges == D(exchange)
    assert fees.other_charges == D(ipft)
    assert fees.sebi_fees == 10
    assert fees.stt == (D(stt) if side is SELL else 0)
    assert fees.stamp_duty == (300 if side is BUY else 0)
    assert fees.gst == (20 + D(exchange) + D(ipft) + 10) * D("0.18")
    assert fees.total_with_slippage - fees.statutory_and_brokerage == 50


def test_unsupported_dates_and_bad_amounts_fail_closed():
    with pytest.raises(ValueError, match="2023"):
        leg_charges(CONFIG, date(2023, 3, 31), SELL, D(100))
    with pytest.raises(TypeError):
        leg_charges(CONFIG, DAY, SELL, 10.0)
    with pytest.raises(TypeError):
        leg_charges(CONFIG, DAY, "SELL", D(1))
    with pytest.raises(ValueError):
        leg_charges(CONFIG, DAY, BUY, D("-0.01"))
    with pytest.raises(ValueError):
        estimate_leg(CONFIG, DAY, BUY, reference_price=D(1), tick_size=D(1), quantity=0)
    with pytest.raises(ValueError):
        round_order_price(D(1), D(0), SELL)
    with pytest.raises(ValueError):
        slippage_per_unit(CONFIG, D("NaN"), D("0.05"))


@pytest.mark.parametrize(
    "premium,tick,expected",
    [
        ("1", "0.05", "0.05"),
        ("20", "0.05", "0.05"),
        ("101", "0.05", "0.2525"),
        ("21", "0.10", "0.10"),
    ],
)
@pytest.mark.parametrize("multiplier", [1, 2])
def test_slippage_allowance(premium, tick, expected, multiplier):
    cfg = replace(CONFIG, slippage_multiplier=D(multiplier))
    assert slippage_per_unit(cfg, D(premium), D(tick)) == D(expected) * multiplier


@pytest.mark.parametrize(
    "side,ref,multiplier,price",
    [
        (BUY, "101", 1, "101.30"),
        (SELL, "101", 1, "100.70"),
        (BUY, "101", 2, "101.55"),
        (SELL, "101", 2, "100.45"),
        (SELL, "0.05", 2, "0"),
        (BUY, "1", 2, "1.10"),
    ],
)
def test_tick_rounding_and_actual_slippage(side, ref, multiplier, price):
    cfg = replace(CONFIG, slippage_multiplier=D(multiplier))
    leg = estimate_leg(
        cfg,
        DAY,
        side,
        reference_price=D(ref),
        tick_size=D("0.05"),
        quantity=150,
    )
    assert leg.fill_price == D(price)
    assert leg.slippage_per_unit == abs(D(price) - D(ref))
    assert leg.charges.slippage == leg.slippage_per_unit * 150
    assert leg.charges.exchange_charges == D(price) * 150 * D("0.0003503")
    assert round_order_price(leg.fill_price, D("0.05"), side) == leg.fill_price


def snapshot():
    def candle(symbol, close):
        return Candle(symbol, Timeframe.M1, FIRST + MINUTE, close, close + 100, D(0), close)

    return SynchronizedMinuteBar(
        FIRST + MINUTE, None, candle("NIFTY-CE", D(80)), candle("NIFTY-PE", D(40))
    )


@pytest.mark.parametrize("multiplier", [1, 2])
def test_round_trip_raw_and_executed_price_pnl_agree(multiplier):
    pos = position()
    cfg = replace(CONFIG, slippage_multiplier=D(multiplier))
    # Both entries executed at 50 (49.85 + 0.15). Stress applies only to future sales.
    entry = pos.entry_fill.combined_charges
    assert entry.slippage == 45
    sales = D(150) * (120 - D("0.30") * multiplier)
    exit_slip = D(18000) - sales
    sell = leg_charges(cfg, DAY, SELL, sales / 2, slippage_inr=exit_slip / 2)
    costs = entry + sell + sell
    assert costs.brokerage == 80
    net = estimate_net_liquidation_pnl(pos, snapshot(), cfg, as_of=FIRST + 2 * MINUTE)
    assert net == D(3045) - costs.total_with_slippage
    assert net == sales - 15000 - costs.statutory_and_brokerage


def test_invalid_or_lookahead_mark_cannot_be_used():
    pos, bar = position(), snapshot()
    now = FIRST + 2 * MINUTE
    for incomplete in (replace(bar, ce=None), replace(bar, pe=None)):
        assert estimate_net_liquidation_pnl(pos, incomplete, CONFIG, as_of=now) is None
    with pytest.raises(ValueError, match="frozen"):
        wrong = replace(bar, ce=replace(bar.ce, symbol="rolling ATM"))
        estimate_net_liquidation_pnl(pos, wrong, CONFIG, as_of=now)
    for invalid in (now - MINUTE, now + MINUTE, now.replace(tzinfo=None)):
        with pytest.raises(ValueError):
            estimate_net_liquidation_pnl(pos, bar, CONFIG, as_of=invalid)
