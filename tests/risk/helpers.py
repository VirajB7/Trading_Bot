"""Matched intents and executed entry fixtures with known reference prices."""

from datetime import date, datetime, timedelta
from decimal import Decimal as D

from models import (
    IST,
    BasketFill,
    BasketIntent,
    BasketNumber,
    EntryReason,
    LegFill,
    OpenBasketPosition,
    OptionContract,
    OptionType,
    OrderSide,
    StrategyConfig,
)
from risk import estimate_leg

CONFIG = StrategyConfig(D(100000))
DAY = date(2025, 3, 25)
FIRST = datetime(2025, 3, 25, 10, 0, tzinfo=IST)
SECOND = FIRST + timedelta(hours=1)
MINUTE = timedelta(minutes=1)
QUOTE = D("49.85")  # Slipped, rounded entry at 50.00


def intent(number=BasketNumber.FIRST):
    first = number is BasketNumber.FIRST
    lots = 2 if first else 1
    ce, pe = (
        OptionContract(
            f"NIFTY-{right.value}", "NIFTY", date(2025, 3, 27), D(23500), right, 75, D("0.05"), DAY
        )
        for right in OptionType
    )
    return BasketIntent(
        f"intent-{number.value}",
        number,
        ce.contract_id,
        pe.contract_id,
        ce,
        pe,
        lots,
        lots * 75,
        EntryReason.BASKET1_BULLISH_EXPANSION
        if first
        else EntryReason.BASKET2_BULLISH_CONTINUATION,
        FIRST if first else SECOND,
        D(23510),
    )


def position(number=BasketNumber.FIRST):
    order = intent(number)
    when = order.decision_time + MINUTE

    def buy(contract):
        leg = estimate_leg(
            CONFIG,
            DAY,
            OrderSide.BUY,
            reference_price=QUOTE,
            tick_size=contract.tick_size,
            quantity=order.quantity_per_leg,
        )
        return LegFill(
            contract,
            OrderSide.BUY,
            order.lots,
            order.quantity_per_leg,
            QUOTE,
            leg.fill_price,
            leg.slippage_per_unit,
            leg.charges,
            when,
            contract.contract_id,
            "s",
        )

    fill = BasketFill(
        order.intent_id, "s", OrderSide.BUY, buy(order.ce_contract), buy(order.pe_contract), True
    )
    risk = D(750) * order.lots
    return OpenBasketPosition(
        order.intent_id,
        number,
        order.ce_contract,
        order.pe_contract,
        order.lots,
        order.quantity_per_leg,
        order.entry_reason,
        order.decision_time,
        fill,
        risk,
        2 * risk,
        when + 60 * MINUTE,
        fill.total_gross_value + fill.combined_charges.statutory_and_brokerage,
    )
