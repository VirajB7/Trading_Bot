"""Pure basket-level thresholds and exits. Daily latches belong to risk."""

from dataclasses import replace
from datetime import datetime, time, timedelta
from decimal import Decimal

from models import (
    BasketNumber,
    ExitIntent,
    ExitReason,
    OpenBasketPosition,
    RiskMode,
    StrategyConfig,
    ensure_ist,
    require_decimal,
    require_positive_decimal,
)
from strategy.v2 import StrategyV2Config, evaluate_v2_exit, fixed_limits_v2


def with_three_pm_exit(config: StrategyConfig) -> StrategyConfig:
    """Keep both baskets eligible until a price/risk exit or the 15:00 IST fill.

    The shared model requires a positive holding period. The entire interval
    from the 09:15 open to 15:00 outlasts every possible entry-to-trigger span.
    Apply before creating positions so their stored deadlines agree.
    """
    return replace(
        config,
        max_holding_minutes=345,
        square_off_trigger_time=time(14, 59),
        square_off_time=time(15, 0),
    )


def basket_limits(
    config: StrategyConfig, number: BasketNumber, gross_premium: Decimal | None = None
) -> tuple[Decimal, Decimal]:
    """Positive stop and target amounts in INR, excluding charges from the basis."""
    if config.risk_mode is RiskMode.PREMIUM_PCT:
        basis = require_positive_decimal(gross_premium, "gross_premium")
        return basis * config.basket_stop_pct, basis * config.basket_target_pct
    if isinstance(config, StrategyV2Config):
        return fixed_limits_v2(config, number)
    risk = (
        config.first_basket_risk_inr
        if number is BasketNumber.FIRST
        else config.second_basket_risk_inr
    )
    return risk, risk * config.reward_multiple


def evaluate_exit(
    position: OpenBasketPosition,
    config: StrategyConfig,
    *,
    as_of: datetime,
    net_pnl_inr: Decimal | None,
    runner_baseline_inr: Decimal | None = None,
    stop_pnl_inr: Decimal | None = None,
) -> ExitIntent | None:
    """Evaluate a synchronized minute close. None denotes missing liquidation data.

    V2 also requires raw stop P&L since entry or the split.
    Supply net liquidation P&L after costs and slippage once. Missing data takes
    priority, then scheduled square-off, holding deadline, and price thresholds.
    """
    if isinstance(config, StrategyV2Config):
        return evaluate_v2_exit(
            position,
            config,
            as_of=as_of,
            net_pnl_inr=net_pnl_inr,
            runner_baseline_inr=runner_baseline_inr,
            stop_pnl_inr=stop_pnl_inr,
        )
    now = ensure_ist(as_of)
    if now <= position.entry_fill_time or now.second or now.microsecond:
        raise ValueError("Expected a minute close after entry")
    risk, target = basket_limits(
        config, position.basket_number, position.entry_fill.total_gross_value
    )
    deadline = min(
        position.max_holding_deadline,
        position.entry_fill_time + timedelta(minutes=config.max_holding_minutes),
    )
    if net_pnl_inr is not None:
        require_decimal(net_pnl_inr, "net_pnl_inr")
    if net_pnl_inr is None:
        reason = ExitReason.MISSING_DATA_INVALIDATION
    elif (
        now.date() != position.entry_fill_time.date()
        or now.time() >= config.square_off_trigger_time
    ):
        reason = ExitReason.EOD_SQUARE_OFF
    elif now >= deadline:
        reason = ExitReason.MAX_HOLDING_TIME
    elif net_pnl_inr <= -risk:
        reason = ExitReason.BASKET_STOP_LOSS
    elif net_pnl_inr >= target:
        reason = ExitReason.BASKET_TAKE_PROFIT
    else:
        return None
    return ExitIntent(
        basket_id=position.basket_id,
        reason=reason,
        decision_time=now,
        ce_contract_id=position.ce_contract.contract_id,
        pe_contract_id=position.pe_contract.contract_id,
        lots=position.lots,
        quantity_per_leg=position.quantity_per_leg,
    )
