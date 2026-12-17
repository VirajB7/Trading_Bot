"""Shared fill construction and settlement for one single-writer trading session."""

from datetime import datetime, timedelta
from decimal import Decimal

from models import (
    ZERO,
    BasketFill,
    BasketIntent,
    ClosedBasketResult,
    DailySessionState,
    ExitIntent,
    ExitReason,
    LegFill,
    OpenBasketPosition,
    OptionContract,
    StrategyConfig,
)
from risk import RiskManager, estimate_leg
from strategy.exits import basket_limits

Intent = BasketIntent | ExitIntent


def basket_id(intent: Intent) -> str:
    return intent.intent_id if isinstance(intent, BasketIntent) else intent.basket_id


def modeled_fill(
    config: StrategyConfig,
    intent: Intent,
    contracts: tuple[OptionContract, OptionContract],
    prices: tuple[Decimal, Decimal],
    when: datetime,
    stream_id: str,
) -> BasketFill:
    """Model both legs from unadjusted quotes. Never use a candle's high or low."""
    legs = []
    for contract, price in zip(contracts, prices, strict=True):
        estimate = estimate_leg(
            config,
            when.date(),
            intent.side,
            reference_price=price,
            tick_size=contract.tick_size,
            quantity=intent.quantity_per_leg,
        )
        legs.append(
            LegFill(
                contract,
                intent.side,
                intent.lots,
                intent.quantity_per_leg,
                price,
                estimate.fill_price,
                estimate.slippage_per_unit,
                estimate.charges,
                when,
                f"{stream_id}-{intent.side.value}-{contract.option_type.value}",
                stream_id,
            )
        )
    return BasketFill(basket_id(intent), stream_id, intent.side, legs[0], legs[1], True)


class Session:
    """Settle only complete baskets. The engine supplies the same state to risk and execution."""

    def __init__(self, risk: RiskManager, state: DailySessionState) -> None:
        self.risk = risk
        self.config = risk.config
        self.state = state

    def _position(self, intent: ExitIntent) -> OpenBasketPosition:
        position = self.state.open_basket
        if (
            position is None
            or intent.basket_id != position.basket_id
            or intent.ce_contract_id != position.ce_contract.contract_id
            or intent.pe_contract_id != position.pe_contract.contract_id
            or intent.quantity_per_leg != position.quantity_per_leg
            or intent.lots != position.lots
            or intent.decision_time < position.entry_fill_time
            or intent.decision_time.date() != self.state.session_date
            or position.entry_fill_time.date() != self.state.session_date
        ):
            raise ValueError("Exit must match the open basket, frozen contracts and session")
        return position

    def _open(self, intent: BasketIntent, fill: BasketFill) -> OpenBasketPosition:
        premium = fill.total_gross_value
        debit = premium + fill.combined_charges.statutory_and_brokerage
        risk, target = basket_limits(self.config, intent.basket_number, premium)
        position = OpenBasketPosition(
            basket_id=intent.intent_id,
            basket_number=intent.basket_number,
            ce_contract=intent.ce_contract,
            pe_contract=intent.pe_contract,
            lots=intent.lots,
            quantity_per_leg=intent.quantity_per_leg,
            entry_reason=intent.entry_reason,
            entry_decision_time=intent.decision_time,
            entry_fill=fill,
            planned_risk_inr=risk,
            planned_target_inr=target,
            max_holding_deadline=fill.fill_time
            + timedelta(minutes=self.config.max_holding_minutes),
            entry_cash_outflow_inr=debit,
        )
        self.risk.account.available_cash_inr -= debit
        self.state.open_basket = position
        self.state.baskets_entered += 1
        return position

    def _close(self, intent: ExitIntent, fill: BasketFill | None) -> ClosedBasketResult:
        position = self._position(intent)
        entry = position.entry_fill
        if fill is None:
            # No defensible liquidation value. Void the simulated debit, exclude
            # this observation from realized P&L and prevent further entries today.
            result = ClosedBasketResult(
                position,
                ExitReason.MISSING_DATA_INVALIDATION,
                intent.decision_time,
                None,
                ZERO,
                ZERO,
                ZERO,
                ZERO,
                data_valid=False,
                invalidation_reason=intent.trigger_detail or "Missing frozen option leg data",
            )
            self.state.session_locked = True
        else:
            costs = entry.combined_charges + fill.combined_charges
            gross = fill.total_gross_value - entry.total_gross_value
            result = ClosedBasketResult(
                position,
                intent.reason,
                intent.decision_time,
                fill,
                gross,
                costs.statutory_and_brokerage,
                costs.slippage,
                gross - costs.statutory_and_brokerage,
            )
            self.state.last_exit_time = fill.fill_time
            self.state.realized_pnl_inr += result.net_pnl_inr

        self.risk.account.available_cash_inr += position.entry_cash_outflow_inr + result.net_pnl_inr
        self.state.open_basket = None
        self.state.closed_baskets.append(result)
        if fill is not None:
            self.risk.monitor(self.state, as_of=fill.fill_time)
        else:
            self.risk.account.equity_inr = self.risk.account.available_cash_inr
        return result
