"""Chronological SPEC §§1–5 replay. The only broker used here is BacktestExecutor."""

from collections.abc import Sequence
from dataclasses import replace
from datetime import date, datetime, time
from decimal import Decimal

from data.metadata import sessions_between
from data.series import MINUTE
from data.storage import DataError
from engine.market import ReplayData, SessionMarket
from engine.metrics import EntryAudit, Mark, ReplayResult, SessionAudit, SkippedEntry
from execution import BacktestExecutor
from models import (
    IST,
    ZERO,
    AccountState,
    BasketIntent,
    BasketNumber,
    DailySessionState,
    ExecutionMode,
    ExitIntent,
    ExitReason,
    OpenBasketPosition,
    RiskMode,
    StraddlePair,
    StrategyConfig,
)
from risk import RiskManager, estimate_net_liquidation_pnl
from strategy.entries import Observation, evaluate_entry, opening_range
from strategy.exits import evaluate_exit
from strategy.indicators import IndicatorCalculator
from strategy.v2 import StrategyV2Config


class _SignalState(DailySessionState):
    """Observe T6's final allowance check without changing its result or the live state.

    evaluate_entry returns None both for no setup and for a budget veto.
    Only a qualifying setup reaches remaining_risk_budget in T6.
    """

    budget_checked = False

    def remaining_risk_budget(self, config: StrategyConfig) -> Decimal:
        self.budget_checked = True
        return super().remaining_risk_budget(config)


class _Replay:
    def __init__(self, data: ReplayData, config: StrategyConfig) -> None:
        self.data = data
        self.config = config
        self.risk = RiskManager(config, AccountState.initialize(config.starting_capital_inr))
        self.indicators = IndicatorCalculator(config)
        self.history: list[Observation] = []
        self.skipped: list[SkippedEntry] = []
        self.marks: list[Mark] = []
        self.incomplete: list[datetime] = []
        self.entries: list[EntryAudit] = []
        self.session_audits: list[SessionAudit] = []

    def _entry(
        self, market: SessionMarket, state: DailySessionState, now: datetime
    ) -> BasketIntent | None:
        config = self.config
        number = BasketNumber(state.baskets_entered + 1)
        lots = (
            config.first_basket_lots if number is BasketNumber.FIRST else config.second_basket_lots
        )
        if state.daily_target_hit and not config.allow_second_after_target:
            return None
        signal_state = _SignalState(**vars(state))
        rejection = None
        pricing = False

        def estimate_premium(pair: StraddlePair, quantity: int, as_of: datetime) -> Decimal | None:
            nonlocal rejection, pricing
            pricing = True
            bar = market.minute(pair.ce.contract_id, pair.pe.contract_id, as_of - MINUTE)
            if bar.ce is None or bar.pe is None:
                rejection = "missing_leg_data"
                return None
            premium = (bar.ce.close + bar.pe.close) * quantity
            if premium <= ZERO:
                rejection = "invalid_premium"
                return None
            return premium

        try:
            intent = evaluate_entry(
                self.history,
                signal_state,
                self.risk.account,
                config,
                self.data.calendar,
                self.data.records,
                as_of=now,
                estimate_premium=estimate_premium,
            )
            if intent is None and signal_state.budget_checked:
                rejection = "insufficient_risk_budget"
        except DataError as exc:
            # Contract selection is attempted only after a setup. Corrupt
            # market data must propagate instead of becoming a skipped setup.
            if pricing:
                raise
            rejection = f"contract_selection: {exc}"
            intent = None
        if rejection:
            self.skipped.append(SkippedEntry(now, number, lots, "signal", rejection))
        if intent is not None:
            self.entries.append(
                EntryAudit(
                    tuple(self.history[-13:]),
                    state.opening_range,
                    state.last_exit_time,
                    not state.session_locked and not self.risk.account.account_shutdown,
                    state.remaining_risk_budget(config),
                    self.risk.account.available_cash_inr,
                    len(
                        sessions_between(self.data.calendar, now.date(), intent.ce_contract.expiry)
                    ),
                    intent.planned_risk_inr,
                )
            )
        return intent

    def _mark(
        self,
        market: SessionMarket,
        state: DailySessionState,
        position: OpenBasketPosition,
        now: datetime,
        *,
        exit_pending: bool,
    ) -> ExitIntent | None:
        bar = market.minute(
            position.ce_contract.contract_id, position.pe_contract.contract_id, now - MINUTE
        )
        pnl = estimate_net_liquidation_pnl(position, bar, self.config, as_of=now)
        partial = state.partial_exit
        stop_pnl = premium = None
        if pnl is not None:
            if self.config.raw_loss_limits:
                assert bar.ce and bar.pe
                premium = (
                    bar.ce.close + bar.pe.close
                ) * position.quantity_per_leg - position.entry_fill.total_reference_value
                stop_pnl = premium - (partial.premium_pnl_inr if partial else ZERO)
            cumulative = pnl + (partial.realized_pnl_inr if partial else ZERO)
            self.marks.append(Mark(now, position.basket_number, cumulative, stop_pnl=stop_pnl))
            reason = self.risk.monitor(
                state,
                as_of=now,
                open_net_pnl_inr=pnl,
                open_premium_pnl_inr=premium,
                exit_pending=exit_pending,
            )
            if reason is not None and not (
                isinstance(self.config, StrategyV2Config)
                and reason is ExitReason.DAILY_PROFIT_TARGET
            ):
                return ExitIntent(
                    position.basket_id,
                    reason,
                    now,
                    position.ce_contract.contract_id,
                    position.pe_contract.contract_id,
                    position.lots,
                    position.quantity_per_leg,
                )
        return evaluate_exit(
            position,
            self.config,
            as_of=now,
            net_pnl_inr=pnl,
            stop_pnl_inr=stop_pnl,
            runner_baseline_inr=partial.runner_baseline_inr if partial else None,
        )

    def _fill(
        self,
        market: SessionMarket,
        broker: BacktestExecutor,
        order: BasketIntent | ExitIntent,
        now: datetime,
    ) -> ExitIntent | None:
        """Settle the prior decision and return any immediate runner safety exit."""
        bar = None
        if (
            isinstance(order, BasketIntent)
            or order.reason is not ExitReason.MISSING_DATA_INVALIDATION
        ):
            bar = market.minute(order.ce_contract_id, order.pe_contract_id, now)
        if isinstance(order, BasketIntent):
            if broker.execute_entry(order, bar) is None:
                assert broker.last_rejection is not None
                self.skipped.append(
                    SkippedEntry(
                        order.decision_time,
                        order.basket_number,
                        order.lots,
                        "fill",
                        broker.last_rejection,
                    )
                )
            return None

        result = broker.execute_exit(order, bar)
        if result is not None:
            self.marks.append(Mark(now, result.position.basket_number, result.net_pnl_inr, True))
            return None

        # A reduction in transit is irrevocable. Recheck the remaining size
        # at the split, including a coincident square-off or hard shutdown.
        state = broker.state
        runner, partial = state.open_basket, state.partial_exit
        assert runner is not None and partial is not None
        baseline = partial.runner_baseline_inr
        self.marks.append(Mark(now, runner.basket_number, state.current_daily_pnl(baseline)))
        if state.session_locked or self.risk.account.account_shutdown:
            reason = self.risk.monitor(
                state,
                as_of=now,
                open_net_pnl_inr=baseline,
                open_premium_pnl_inr=partial.premium_pnl_inr,
            )
            assert reason is not None
            return replace(order, reason=reason, decision_time=now)
        if now.time() == self.config.square_off_trigger_time:
            return replace(order, reason=ExitReason.EOD_SQUARE_OFF, decision_time=now)
        return None

    def session(self, day: date, *, warmup: bool) -> DailySessionState:
        market = SessionMarket(self.data, day)
        self.incomplete.extend(market.incomplete)
        state = DailySessionState(day)
        broker = BacktestExecutor(self.risk, state)
        config = self.config
        pending: BasketIntent | ExitIntent | None = None
        now = market.window.start
        while now < market.window.end:
            now += MINUTE
            bar = market.completed.get(now)
            if bar is not None:
                self.history.append((bar, self.indicators.update(bar, as_of=now)))
            if warmup:
                continue
            if now.time() == config.opening_range_end:
                state.opening_range = opening_range([b for b, _ in self.history], config, as_of=now)

            # First close [now-1m, now). An exit in transit is irrevocable,
            # but its final exposed minute still matters for risk and data gaps.
            decision: BasketIntent | ExitIntent | None = None
            if state.open_basket is not None and not (
                isinstance(pending, ExitIntent)
                and pending.reason is ExitReason.MISSING_DATA_INVALIDATION
            ):
                decision = self._mark(
                    market,
                    state,
                    state.open_basket,
                    now,
                    exit_pending=isinstance(pending, ExitIntent),
                )
            elif (
                pending is None
                and bar is not None
                and state.opening_range is not None
                and not state.session_locked
                and not self.risk.account.account_shutdown
                and state.baskets_entered < config.max_baskets_per_day
                and (now + MINUTE).time() < config.square_off_trigger_time
            ):
                decision = self._entry(market, state, now)

            # Then settle only the decision from the PRIOR clock tick at this
            # minute's open. No signal observes this opening price or close.
            if pending is not None:
                if (
                    isinstance(pending, ExitIntent)
                    and isinstance(decision, ExitIntent)
                    and decision.reason is ExitReason.MISSING_DATA_INVALIDATION
                ):
                    pending = replace(
                        decision,
                        decision_time=pending.decision_time,
                        trigger_detail="Missing pre-fill mark",
                    )
                pending = self._fill(market, broker, pending, now)
            else:
                pending = decision

        # The clock runs independently of data coverage. Even a truncated
        # session must end flat without inventing an executable price.
        if state.open_basket is not None:
            invalid = evaluate_exit(
                state.open_basket,
                config,
                as_of=market.window.end,
                net_pnl_inr=None,
                runner_baseline_inr=state.partial_exit.runner_baseline_inr
                if state.partial_exit
                else None,
            )
            assert invalid is not None
            result = broker.execute_exit(invalid, None)
            assert result is not None
            self.marks.append(
                Mark(market.window.end, result.position.basket_number, result.net_pnl_inr, True)
            )
        if state.closed_baskets:
            # Resolve spot event prices only after settlement. Never read additional legs.
            decisions = {
                t
                for b in state.closed_baskets
                for t in (b.position.entry_decision_time, b.exit_decision_time)
            }
            fills = {
                f.fill_time
                for b in state.closed_baskets
                for f in (b.position.entry_fill, b.exit_fill)
                if f
            }
            for basket in state.closed_baskets:
                if basket.partial_exit:
                    decisions.add(basket.partial_exit.decision_time)
                    fills.add(basket.partial_exit.fill.fill_time)
            self.session_audits.append(
                SessionAudit(
                    day,
                    state.opening_range,
                    tuple(o for o in self.history if o[0].session_date == day),
                    tuple(
                        b for b in market.spot if b.timestamp in fills or b.close_time in decisions
                    ),
                )
            )
        self.history = self.history[-12:]
        return state


def run_replay(
    data: ReplayData,
    config: StrategyConfig,
    *,
    trade_sessions: Sequence[date],
    warmup_sessions: Sequence[date] = (),
) -> ReplayResult:
    """Run only explicit dates with fresh capital, indicators and drawdown guard."""
    warmup, trade = tuple(warmup_sessions), tuple(trade_sessions)
    days = warmup + trade
    if not trade or days != tuple(sorted(set(days))):
        raise ValueError("Require strictly increasing warmup sessions followed by trade sessions")
    if not set(days).issubset(data.calendar.sessions):
        raise ValueError("Replay dates must be exchange sessions")
    if config.execution_mode is not ExecutionMode.BACKTEST:
        raise ValueError("Replay requires backtest mode")
    start = datetime.combine(trade[0], config.square_off_trigger_time, IST)
    end = datetime.combine(trade[0], config.square_off_time, IST)
    if not time(9, 15) <= start.time() < end.time() < time(15, 30):
        raise ValueError("Expected a regular-session square-off open")
    if end - start != MINUTE or start.second or start.microsecond:
        raise ValueError("Square-off must be exactly one minute after the trigger")
    replay = _Replay(data, config)
    for day in warmup:
        replay.session(day, warmup=True)
    sessions = tuple(replay.session(day, warmup=False) for day in trade)
    return ReplayResult(
        config,
        warmup,
        sessions,
        replay.risk.account,
        tuple(replay.skipped),
        tuple(replay.marks),
        tuple(replay.incomplete),
        tuple(replay.entries),
        tuple(replay.session_audits),
    )


def compare_risk_modes(
    data: ReplayData,
    config: StrategyConfig,
    *,
    trade_sessions: Sequence[date],
    warmup_sessions: Sequence[date] = (),
) -> dict[RiskMode, ReplayResult]:
    """Independent accounts and identical input dates, rules and cost assumptions."""
    trade, warmup = tuple(trade_sessions), tuple(warmup_sessions)
    return {
        mode: run_replay(
            data, replace(config, risk_mode=mode), trade_sessions=trade, warmup_sessions=warmup
        )
        for mode in RiskMode
    }
