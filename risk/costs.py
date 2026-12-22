"""FYERS Standard intraday NSE equity option estimates (SPEC §§3–4).

Apply rates to executed premium without intermediate rounding. These are
backtest estimates, not contract-note rounding or exercise/clearing fees.
"""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from models import (
    ZERO,
    BasketNumber,
    CostBreakdown,
    ExecutionMode,
    OpenBasketPosition,
    OrderSide,
    StrategyConfig,
    SynchronizedMinuteBar,
    ensure_ist,
    require_non_negative_decimal,
    require_positive_decimal,
)
from strategy.v2 import StrategyV2Config

_CRORE = Decimal("10000000")


@dataclass(frozen=True)
class _Rates:
    """Rupees per crore of executed premium on each applicable side."""

    exchange: Decimal
    ipft: Decimal
    sell_stt: Decimal


# NSE/FA/56129, 61137, 64232 and 73061. Before uniform pricing in Oct 2024
# use the highest published incremental slab as a retail backtest proxy.
# FYERS STT notices effective 1 Oct 2024 and 1 Apr 2026.
_SCHEDULE = (
    (date(2026, 4, 1), _Rates(Decimal("3552.99"), Decimal("0.01"), Decimal("15000"))),
    (date(2026, 3, 1), _Rates(Decimal("3552.99"), Decimal("0.01"), Decimal("10000"))),
    (date(2024, 10, 1), _Rates(Decimal("3503"), Decimal("50"), Decimal("10000"))),
    (date(2024, 4, 1), _Rates(Decimal("4950"), Decimal("50"), Decimal("6250"))),
    (date(2023, 4, 1), _Rates(Decimal("5000"), Decimal("50"), Decimal("6250"))),
)


def _rates(trade_date: date) -> _Rates:
    for effective, rates in _SCHEDULE:
        if trade_date >= effective:
            return rates
    raise ValueError("NSE options cost history starts on 2023-04-01")


def leg_charges(
    config: StrategyConfig,
    trade_date: date,
    side: OrderSide,
    turnover_inr: Decimal,
    *,
    slippage_inr: Decimal = ZERO,
) -> CostBreakdown:
    """Charge one executed leg order, aggregated across any partial executions.

    Pass fill price times units for turnover. IPFT goes in other_charges.
    Slippage is reported separately for attribution only.
    """
    if not isinstance(side, OrderSide):
        raise TypeError("side must be OrderSide")
    turnover = require_non_negative_decimal(turnover_inr, "turnover_inr")
    rates = _rates(trade_date)
    crores = turnover / _CRORE
    brokerage = config.brokerage_per_leg_order_inr
    exchange = crores * rates.exchange
    ipft = crores * rates.ipft
    sebi = crores * 10
    return CostBreakdown(
        brokerage=brokerage,
        exchange_charges=exchange,
        other_charges=ipft,
        sebi_fees=sebi,
        stt=crores * rates.sell_stt if side is OrderSide.SELL else ZERO,
        stamp_duty=crores * 300 if side is OrderSide.BUY else ZERO,
        gst=(brokerage + exchange + sebi + ipft) * Decimal("0.18"),
        slippage=slippage_inr,
    )


def slippage_per_unit(config: StrategyConfig, premium: Decimal, tick_size: Decimal) -> Decimal:
    """Adverse allowance before order-price rounding or the zero price bound."""
    require_non_negative_decimal(premium, "premium")
    require_positive_decimal(tick_size, "tick_size")
    return max(tick_size, premium * config.slippage_pct) * config.slippage_multiplier


def round_order_price(price: Decimal, tick_size: Decimal, side: OrderSide) -> Decimal:
    """Round outward to whole ticks, up for buys and down for sells."""
    require_non_negative_decimal(price, "price")
    require_positive_decimal(tick_size, "tick_size")
    if not isinstance(side, OrderSide):
        raise TypeError("side must be OrderSide")
    rounding = ROUND_CEILING if side is OrderSide.BUY else ROUND_FLOOR
    return (price / tick_size).to_integral_value(rounding=rounding) * tick_size


@dataclass(frozen=True)
class LegEstimate:
    """Modeled values for one LegFill, including realized tick rounding."""

    fill_price: Decimal
    slippage_per_unit: Decimal
    charges: CostBreakdown


def estimate_leg(
    config: StrategyConfig,
    trade_date: date,
    side: OrderSide,
    *,
    reference_price: Decimal,
    tick_size: Decimal,
    quantity: int,
    split_sale: bool = False,
) -> LegEstimate:
    """Model one order from an unslipped quote. A worthless sale returns zero."""
    if type(quantity) is not int or quantity <= 0:
        raise ValueError("quantity must be a positive integer")
    allowance = slippage_per_unit(config, reference_price, tick_size)
    adjusted = reference_price + allowance if side is OrderSide.BUY else reference_price - allowance
    price = round_order_price(max(ZERO, adjusted), tick_size, side)
    slip = abs(price - reference_price)
    if (
        isinstance(config, StrategyV2Config)
        and config.execution_mode is ExecutionMode.BACKTEST
        and config.backtest_round_trip_inr is not None
    ):
        # Each buy and full exit leg gets 1/4. Two half sales share the exit fee.
        charges = CostBreakdown(
            other_charges=config.backtest_round_trip_inr / (8 if split_sale else 4),
            slippage=slip * quantity,
        )
    else:
        charges = leg_charges(
            config, trade_date, side, price * quantity, slippage_inr=slip * quantity
        )
    return LegEstimate(price, slip, charges)


def estimate_net_liquidation_pnl(
    position: OpenBasketPosition,
    bar: SynchronizedMinuteBar,
    config: StrategyConfig,
    *,
    as_of: datetime,
) -> Decimal | None:
    """Mark frozen legs at this completed minute. Missing legs invalidate the mark."""
    now = ensure_ist(as_of)
    if bar.ce is None or bar.pe is None:
        return None
    if (
        bar.ce.close_time != now
        or now <= position.entry_fill_time
        or now.date() != position.entry_fill_time.date()
        or now.second
        or now.microsecond
    ):
        raise ValueError("Expected this session's completed minute after entry")
    if (
        bar.ce.symbol != position.ce_contract.contract_id
        or bar.pe.symbol != position.pe_contract.contract_id
    ):
        raise ValueError("Liquidation prices must match the frozen contracts")

    ce, pe = (
        estimate_leg(
            config,
            now.date(),
            OrderSide.SELL,
            reference_price=candle.close,
            tick_size=position.ce_contract.tick_size,
            quantity=position.quantity_per_leg,
            split_sale=position.basket_number is BasketNumber.FIRST and position.lots == 1,
        )
        for candle in (bar.ce, bar.pe)
    )
    return position.estimate_net_pnl(
        ce.fill_price,
        pe.fill_price,
        (ce.charges + pe.charges).statutory_and_brokerage,
    )
