"""Daily and account controls. Execution owns orders and settled cash flows."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from models import (
    ZERO,
    AccountState,
    BasketFill,
    BasketIntent,
    BasketNumber,
    DailySessionState,
    ExitIntent,
    ExitReason,
    OrderSide,
    ShutdownReason,
    StrategyConfig,
    ensure_ist,
    require_decimal,
)
from risk.costs import estimate_leg
from risk.drawdown import DrawdownGuard
from strategy.exits import basket_limits
from strategy.v2 import StrategyV2Config


@dataclass(frozen=True)
class EntryCheck:
    """Fill-time estimates for the entire immutable intent, even when rejected."""

    required_cash_inr: Decimal
    planned_risk_inr: Decimal
    planned_target_inr: Decimal
    rejection: str | None = None

    @property
    def allowed(self) -> bool:
        return self.rejection is None


def _lock(state: DailySessionState, reason: ShutdownReason) -> None:
    if not state.session_locked:
        state.session_locked = True
        state.lock_reason = reason


class RiskManager:
    """Use one account across sessions and a fresh DailySessionState each day.

    Call monitor on each synchronized mark and again after booking a close.
    V2 reduces Basket 1 on its first daily target. Execution must
    keep a pending exit until reconciled, even if the next mark recovers.
    """

    def __init__(
        self,
        config: StrategyConfig,
        account: AccountState,
        *,
        checkpoint_path: Path | None = None,
    ) -> None:
        self.config = config
        self.account = account
        self._drawdown = DrawdownGuard(account, config.max_account_drawdown_pct, checkpoint_path)

    def check_entry(
        self,
        state: DailySessionState,
        intent: BasketIntent,
        *,
        ce_price: Decimal,
        pe_price: Decimal,
    ) -> EntryCheck:
        """Reprice both raw quotes before submission. Never resize or reserve cash."""
        config = self.config
        number = intent.basket_number
        quantity = intent.quantity_per_leg
        ce, pe = (
            estimate_leg(
                config,
                intent.decision_time.date(),
                OrderSide.BUY,
                reference_price=price,
                tick_size=intent.ce_contract.tick_size,
                quantity=quantity,
            )
            for price in (ce_price, pe_price)
        )
        premium = (ce.fill_price + pe.fill_price) * quantity
        cash = premium + (ce.charges + pe.charges).statutory_and_brokerage
        risk, target = basket_limits(config, number, premium)
        expected_lots = (
            config.first_basket_lots if number is BasketNumber.FIRST else config.second_basket_lots
        )
        if state.open_basket is None and intent.decision_time.date() == state.session_date:
            # A settled fill may itself cross a boundary between minute marks.
            self._daily_event(state, state.current_daily_pnl())
        rejection = None
        if intent.decision_time.date() != state.session_date:
            rejection = "wrong_session"
        elif self._drawdown.check(intent.decision_time):
            rejection = "account_shutdown"
        elif state.session_locked:
            rejection = "session_locked"
        elif state.open_basket is not None:
            rejection = "already_open"
        elif (
            state.baskets_entered >= config.max_baskets_per_day
            or number.value != state.baskets_entered + 1
            or intent.lots != expected_lots
            or (state.daily_target_hit and number is not BasketNumber.SECOND)
        ):
            rejection = "invalid_basket"
        elif number is BasketNumber.FIRST and not (
            config.first_entry_start <= intent.decision_time.time() <= config.first_entry_end
        ):
            rejection = "entry_timing"
        elif number is BasketNumber.SECOND and (
            state.last_exit_time is None
            or ensure_ist(state.last_exit_time).date() != state.session_date
            or intent.decision_time - state.last_exit_time
            < timedelta(minutes=config.second_entry_cooldown_minutes)
            or intent.decision_time.time() >= config.second_entry_cutoff
        ):
            rejection = "reentry_timing"
        elif cash > self.account.available_cash_inr:
            rejection = "insufficient_cash"
        elif risk > state.remaining_risk_budget(config):
            rejection = "insufficient_risk_budget"
        return EntryCheck(cash, risk, target, rejection)

    def monitor(
        self,
        state: DailySessionState,
        *,
        as_of: datetime,
        open_net_pnl_inr: Decimal | None = None,
        open_premium_pnl_inr: Decimal | None = None,
        exit_pending: bool = False,
    ) -> ExitReason | None:
        """Enforce account and daily limits before evaluating basket-only exits.

        Available cash must reflect settled fills. While open, restore the
        entry debit before adding net P&L, which already includes both sides'
        costs. Realized results are already in cash. Never compound prior marks.
        V2 needs raw movement from entry for the entire remaining quantity.
        During Basket 1 exit transit, defer only the profit floor to settlement.
        """
        now = ensure_ist(as_of)
        if now.date() != state.session_date:
            raise ValueError("Mark outside trading session")
        position = state.open_basket
        if position is None:
            if open_net_pnl_inr is not None or open_premium_pnl_inr is not None:
                raise ValueError("Unexpected open P&L while flat")
            unrealized = ZERO
            equity = self.account.available_cash_inr
        else:
            if (
                now < position.entry_fill_time
                or position.entry_fill_time.date() != state.session_date
            ):
                raise ValueError("Mark does not match open position time")
            unrealized = require_decimal(open_net_pnl_inr, "open_net_pnl_inr")
            equity = self.account.available_cash_inr + position.entry_cash_outflow_inr + unrealized
        daily_event = self._daily_event(
            state,
            state.current_daily_pnl(unrealized),
            open_premium=open_premium_pnl_inr,
            defer_floor=exit_pending and position is not None and state.baskets_entered == 1,
        )
        self.account.equity_inr = equity
        if self._drawdown.check(now):
            return ExitReason.ACCOUNT_DRAWDOWN
        return daily_event

    def _daily_event(
        self,
        state: DailySessionState,
        daily: Decimal,
        *,
        open_premium: Decimal | None = None,
        defer_floor: bool = False,
    ) -> ExitReason | None:
        """Latch daily limits even if the same mark also shuts down the account."""
        if state.session_locked:
            return {
                ShutdownReason.DAILY_LOSS_LIMIT: ExitReason.DAILY_LOSS_LIMIT,
                ShutdownReason.POST_TARGET_PROFIT_FLOOR: ExitReason.POST_TARGET_PROFIT_FLOOR,
                ShutdownReason.INCOMPLETE_FILL_RECONCILIATION: ExitReason.INCOMPLETE_FILL_SHUTDOWN,
            }.get(state.lock_reason)
        config = self.config
        loss_basis = daily
        if config.raw_loss_limits:
            loss_basis = state.realized_premium_pnl_inr
            if state.open_basket is not None:
                loss_basis += require_decimal(open_premium, "open_premium_pnl_inr")
        if loss_basis <= -config.daily_loss_limit_inr:
            _lock(state, ShutdownReason.DAILY_LOSS_LIMIT)
            return ExitReason.DAILY_LOSS_LIMIT
        if state.daily_target_hit:
            if not defer_floor and daily <= config.post_target_profit_floor_inr:
                _lock(state, ShutdownReason.POST_TARGET_PROFIT_FLOOR)
                return ExitReason.POST_TARGET_PROFIT_FLOOR
        elif daily >= config.daily_profit_target_inr and (
            not isinstance(config, StrategyV2Config)
            or (
                state.open_basket is not None
                and state.open_basket.basket_number is BasketNumber.FIRST
                and state.open_basket.lots == 2
                and state.partial_exit is None
            )
        ):
            state.daily_target_hit = True
            return ExitReason.DAILY_PROFIT_TARGET
        return None

    def operator_reset(self, state: DailySessionState) -> None:
        """Explicitly rebase the account while flat. Preserve all daily locks."""
        if state.open_basket is not None:
            raise ValueError("Flatten before resetting account drawdown")
        self._drawdown.reset()

    @staticmethod
    def check_reconciliation(
        state: DailySessionState, expected: BasketIntent | ExitIntent, fill: BasketFill
    ) -> ExitReason | None:
        """Signal cancellation and residual flattening to T8 on any mismatch."""
        ce, pe = fill.ce_fill, fill.pe_fill
        if (
            not fill.is_complete
            or ce is None
            or pe is None
            or fill.side is not expected.side
            or ce.contract.contract_id != expected.ce_contract_id
            or pe.contract.contract_id != expected.pe_contract_id
            or ce.lots != expected.lots
            or ce.quantity != expected.quantity_per_leg
            or ce.fill_time.date() != state.session_date
            or pe.fill_time.date() != state.session_date
            or expected.decision_time.date() != state.session_date
            or min(ce.fill_time, pe.fill_time) < expected.decision_time
            or (
                isinstance(expected, BasketIntent)
                and (ce.contract != expected.ce_contract or pe.contract != expected.pe_contract)
            )
            or (isinstance(expected, ExitIntent) and fill.basket_id != expected.basket_id)
        ):
            _lock(state, ShutdownReason.INCOMPLETE_FILL_RECONCILIATION)
            return ExitReason.INCOMPLETE_FILL_SHUTDOWN
        return None
