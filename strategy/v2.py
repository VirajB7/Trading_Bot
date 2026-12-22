"""Pure decisions for the fixed-INR two-lot strategy (T11)."""

from dataclasses import dataclass
from datetime import datetime, time
from decimal import Decimal

from models import BasketNumber, ExitIntent, OpenBasketPosition, StrategyConfig


@dataclass(frozen=True)
class StrategyV2Config(StrategyConfig):
    """Fixed-INR settings for the T11 strategy, independent of v1 defaults."""

    first_basket_risk_inr: Decimal = Decimal("1000")
    second_basket_risk_inr: Decimal = Decimal("500")
    allow_second_after_target: bool = False
    max_holding_minutes: int = 345
    square_off_trigger_time: time = time(14, 59)
    square_off_time: time = time(15, 0)


def fixed_limits_v2(config: StrategyV2Config, number: BasketNumber) -> tuple[Decimal, Decimal]:
    """Return positive net stop and target amounts for a new entry."""
    # TODO(user): Keep the two-lot target independent of the lower stop (SPEC.md §3).
    # Steps:
    # 1. Select the planned risk for the requested basket number.
    # 2. Use the daily target for the first basket and 2R for the second.
    # 3. Return the stop and target as positive Decimal amounts.
    raise NotImplementedError("TODO(user): fixed_limits_v2")


def evaluate_v2_exit(
    position: OpenBasketPosition,
    config: StrategyV2Config,
    *,
    as_of: datetime,
    net_pnl_inr: Decimal | None,
    runner_baseline_inr: Decimal | None = None,
) -> ExitIntent | None:
    """Evaluate one completed minute after checking account and daily hard limits.

    net_pnl_inr covers only the still-open lots, net of their allocated entry
    charges and estimated exit costs. A retained lot needs its net liquidation
    value at the partial fill as a fixed baseline. A new entry has no baseline.
    """
    # TODO(user): Choose the exit reason and equal CE/PE sale size (SPEC.md §3).
    # Steps:
    # 1. Validate the completed minute, fixed mode, size and Decimal inputs.
    # 2. Invalidate missing marks and prioritize the 14:59 full exit.
    # 3. With two lots, close both at −₹1,000 or sell one at +₹3,000.
    # 4. For the retained lot, compare the change since the split to −₹500/+₹1,000.
    # 5. Use the new one-lot entry's own P&L if this is Basket 2.
    # 6. Return None to hold, otherwise use the frozen contracts and dated lot size.
    raise NotImplementedError("TODO(user): evaluate_v2_exit")
