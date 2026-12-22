"""Shared fill construction and settlement for one single-writer trading session."""

from datetime import datetime, timedelta
from decimal import Decimal

from models import (
    ZERO,
    BasketFill,
    BasketIntent,
    BasketNumber,
    ClosedBasketResult,
    DailySessionState,
    ExitIntent,
    ExitReason,
    LegFill,
    OpenBasketPosition,
    OptionContract,
    PartialExit,
    StrategyConfig,
)
from risk import RiskManager, estimate_leg
from strategy.exits import basket_limits
from strategy.v2 import StrategyV2Config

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
    *,
    split_sale: bool = False,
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
            split_sale=split_sale,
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
            or intent.quantity_per_leg != intent.lots * position.ce_contract.lot_size
            or intent.decision_time < position.entry_fill_time
            or intent.decision_time.date() != self.state.session_date
            or position.entry_fill_time.date() != self.state.session_date
        ):
            raise ValueError("Exit must match the open basket, frozen contracts and session")
        partial = self.state.partial_exit
        if partial and intent.decision_time < partial.fill.fill_time:
            raise ValueError("Exit precedes the partial fill")
        if (
            isinstance(self.config, StrategyV2Config)
            and intent.reason is ExitReason.DAILY_PROFIT_TARGET
        ):
            if (
                position.basket_number is not BasketNumber.FIRST
                or position.lots != 2
                or partial is not None
                or intent.lots != 1
                or intent.decision_time <= position.entry_fill_time
                or intent.decision_time.time() >= self.config.square_off_trigger_time
            ):
                raise ValueError("Only the initial two-lot target may reduce Basket 1")
        elif intent.lots != position.lots:
            raise ValueError("Exit must match the frozen basket size")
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

    def _reduce(self, position: OpenBasketPosition, intent: ExitIntent, fill: BasketFill) -> None:
        """Book the sold half and retain the other half of the same buy orders."""

        basis = position.entry_cash_outflow_inr / 2
        proceeds = fill.total_gross_value - fill.combined_charges.statutory_and_brokerage
        # Same unit fills, fees and basis on both halves at the split.
        realized = proceeds - basis
        partial = PartialExit(position, intent.decision_time, fill, realized, realized)
        runner = partial.runner_position(*basket_limits(self.config, BasketNumber.SECOND))
        self.risk.account.available_cash_inr += proceeds
        self.state.realized_pnl_inr += realized
        self.state.daily_target_hit = True
        self.state.open_basket = runner
        self.state.partial_exit = partial
        self.risk.monitor(
            self.state,
            as_of=fill.fill_time,
            open_net_pnl_inr=partial.runner_baseline_inr,
            open_premium_pnl_inr=partial.premium_pnl_inr,
        )

    def _close(self, intent: ExitIntent, fill: BasketFill | None) -> ClosedBasketResult | None:
        """Return None only after a successful reduction. Invalidation always ends the basket."""
        position = self._position(intent)
        if fill is not None and intent.lots < position.lots:
            self._reduce(position, intent, fill)
            return None

        partial = self.state.partial_exit
        entry = position.entry_fill
        gross = fees = slippage = ZERO
        if partial is not None:
            # Missing runner prices void only its debit. Preserve the first sale
            # and its allocated entry costs without inventing a second sale.
            gross, costs = partial.totals(fill)
            fees, slippage = costs.statutory_and_brokerage, costs.slippage
        elif fill is not None:
            costs = entry.combined_charges + fill.combined_charges
            gross = fill.total_gross_value - entry.total_gross_value
            fees, slippage = costs.statutory_and_brokerage, costs.slippage

        result = ClosedBasketResult(
            partial.original if partial else position,
            intent.reason if fill else ExitReason.MISSING_DATA_INVALIDATION,
            intent.decision_time,
            fill,
            gross,
            fees,
            slippage,
            gross - fees,
            data_valid=fill is not None,
            invalidation_reason=None
            if fill
            else intent.trigger_detail or "Missing frozen option leg data",
            partial_exit=partial,
        )
        incremental = result.net_pnl_inr - (partial.realized_pnl_inr if partial else ZERO)
        self.risk.account.available_cash_inr += position.entry_cash_outflow_inr + incremental
        self.state.realized_pnl_inr += incremental
        self.state.open_basket = None
        self.state.partial_exit = None
        self.state.closed_baskets.append(result)
        if fill is not None:
            self.state.last_exit_time = fill.fill_time
            self.risk.monitor(self.state, as_of=fill.fill_time)
        else:
            self.state.session_locked = True
            self.risk.account.equity_inr = self.risk.account.available_cash_inr
        return result
