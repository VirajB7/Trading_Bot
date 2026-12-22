"""Pure decisions for the fixed-INR two-lot strategy (T11)."""

from dataclasses import dataclass
from datetime import datetime, time
from decimal import Decimal
from typing import ClassVar

from models import (
    BasketNumber,
    ExitIntent,
    ExitReason,
    OpenBasketPosition,
    RiskMode,
    StrategyConfig,
    ensure_ist,
    require_decimal,
    require_non_negative_decimal,
)


@dataclass(frozen=True)
class StrategyV2Config(StrategyConfig):
    """Fixed-INR settings for the T11 strategy, independent of v1 defaults."""

    raw_loss_limits: ClassVar[bool] = True
    backtest_round_trip_inr: Decimal | None = Decimal("150")
    first_basket_risk_inr: Decimal = Decimal("1000")
    second_basket_risk_inr: Decimal = Decimal("500")
    allow_second_after_target: bool = False
    max_holding_minutes: int = 345
    square_off_trigger_time: time = time(14, 59)
    square_off_time: time = time(15, 0)

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.backtest_round_trip_inr is not None:
            require_non_negative_decimal(self.backtest_round_trip_inr, "backtest_round_trip_inr")
        if self.risk_mode is not RiskMode.FIXED_INR:
            raise ValueError("Strategy v2 requires fixed_inr")
        if (self.first_basket_lots, self.second_basket_lots) != (2, 1):
            raise ValueError("Strategy v2 requires two lots followed by one lot")
        if self.allow_second_after_target:
            raise ValueError("Strategy v2 ends entries after the daily target")


def fixed_limits_v2(config: StrategyV2Config, number: BasketNumber) -> tuple[Decimal, Decimal]:
    """Return positive raw stop and net target amounts for a new entry."""
    if config.risk_mode is not RiskMode.FIXED_INR:
        raise ValueError("Strategy v2 requires fixed_inr")
    if number is BasketNumber.FIRST:
        return config.first_basket_risk_inr, config.daily_profit_target_inr
    return config.second_basket_risk_inr, config.second_basket_risk_inr * config.reward_multiple


def evaluate_v2_exit(
    position: OpenBasketPosition,
    config: StrategyV2Config,
    *,
    as_of: datetime,
    net_pnl_inr: Decimal | None,
    runner_baseline_inr: Decimal | None = None,
    stop_pnl_inr: Decimal | None = None,
) -> ExitIntent | None:
    """Evaluate one completed minute after checking account and daily hard limits.

    stop_pnl_inr is the raw premium movement since entry or the partial sale,
    multiplied by current quantity. Only this value can trigger a basket stop.
    net_pnl_inr covers only the still-open lots, net of their allocated entry
    charges and estimated exit costs. A retained lot needs its net liquidation
    value at the partial fill as a fixed baseline. A new entry has no baseline.
    """
    now = ensure_ist(as_of)
    if now <= position.entry_fill_time or now.second or now.microsecond:
        raise ValueError("Expected a completed minute after entry")
    first = position.basket_number is BasketNumber.FIRST
    lots = position.lots
    if lots not in ((1, 2) if first else (1,)):
        raise ValueError("Invalid v2 position size")
    runner = first and lots == 1
    if runner != (runner_baseline_inr is not None):
        raise ValueError("A baseline is required exclusively for the retained lot")
    if runner_baseline_inr is not None:
        require_decimal(runner_baseline_inr, "runner_baseline_inr")
    if net_pnl_inr is not None:
        require_decimal(net_pnl_inr, "net_pnl_inr")
    risk, target = fixed_limits_v2(
        config, BasketNumber.SECOND if runner else position.basket_number
    )
    if net_pnl_inr is None:
        reason = ExitReason.MISSING_DATA_INVALIDATION
    elif (
        now.date() != position.entry_fill_time.date()
        or now.time() >= config.square_off_trigger_time
    ):
        reason = ExitReason.EOD_SQUARE_OFF
    else:
        pnl = net_pnl_inr if runner_baseline_inr is None else net_pnl_inr - runner_baseline_inr
        if require_decimal(stop_pnl_inr, "stop_pnl_inr") <= -risk:
            reason = ExitReason.BASKET_STOP_LOSS
        elif pnl < target:
            return None
        elif lots == 2:
            reason = ExitReason.DAILY_PROFIT_TARGET
            lots = 1
        else:
            reason = ExitReason.BASKET_TAKE_PROFIT
    return ExitIntent(
        position.basket_id,
        reason,
        now,
        position.ce_contract.contract_id,
        position.pe_contract.contract_id,
        lots,
        lots * position.ce_contract.lot_size,
    )
