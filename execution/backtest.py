"""Strict t+1 minute execution of strategy and risk decisions (SPEC §4)."""

from datetime import timedelta

from execution.session import Intent, Session, basket_id, modeled_fill
from models import (
    BasketFill,
    BasketIntent,
    BasketNumber,
    ClosedBasketResult,
    DailySessionState,
    ExecutionMode,
    ExitIntent,
    ExitReason,
    OpenBasketPosition,
    SynchronizedMinuteBar,
)
from risk import RiskManager


class BacktestExecutor(Session):
    """Submit the exact next snapshot, or None for a missing minute. Never search ahead."""

    def __init__(self, risk: RiskManager, state: DailySessionState) -> None:
        super().__init__(risk, state)
        if self.config.execution_mode is not ExecutionMode.BACKTEST:
            raise ValueError("Expected backtest mode")
        self.last_rejection: str | None = None

    def _fill(self, intent: Intent, bar: SynchronizedMinuteBar | None) -> BasketFill | None:
        decision = intent.decision_time
        when = decision + timedelta(minutes=1)
        if (
            decision.second
            or decision.microsecond
            or decision.date() != self.state.session_date
            or when.date() != self.state.session_date
            or when.time() > self.config.square_off_time
            or (bar is not None and bar.timestamp != when)
        ):
            raise ValueError("Expected the following minute's open in this session")
        if (
            isinstance(intent, ExitIntent)
            and intent.reason is ExitReason.EOD_SQUARE_OFF
            and (
                decision.time() != self.config.square_off_trigger_time
                or when.time() != self.config.square_off_time
            )
        ):
            raise ValueError("Expected the configured EOD trigger and square-off times")
        if bar is None or bar.ce is None or bar.pe is None:
            return None
        if bar.ce.symbol != intent.ce_contract_id or bar.pe.symbol != intent.pe_contract_id:
            raise ValueError("Fill bars must match the frozen contracts")
        if isinstance(intent, BasketIntent):
            check = self.risk.check_entry(
                self.state, intent, ce_price=bar.ce.open, pe_price=bar.pe.open
            )
            if not check.allowed:
                self.last_rejection = check.rejection
                return None
            source = intent
        else:
            source = self._position(intent)
        return modeled_fill(
            self.config,
            intent,
            (source.ce_contract, source.pe_contract),
            (bar.ce.open, bar.pe.open),
            when,
            f"bt-{basket_id(intent)}-{intent.side.value}"
            + ("-runner" if self.state.partial_exit else ""),
            split_sale=isinstance(intent, ExitIntent)
            and source.basket_number is BasketNumber.FIRST
            and intent.lots == 1,
        )

    def execute_entry(
        self, intent: BasketIntent, fill_bar: SynchronizedMinuteBar | None
    ) -> OpenBasketPosition | None:
        """Skip missing or risk-rejected entries without reserving cash or a basket slot."""
        self.last_rejection = None
        fill = self._fill(intent, fill_bar)
        if fill is None:
            self.last_rejection = self.last_rejection or "missing_leg_data"
            return None
        return self._open(intent, fill)

    def execute_exit(
        self, intent: ExitIntent, fill_bar: SynchronizedMinuteBar | None
    ) -> ClosedBasketResult | None:
        """Return None for a settled reduction. Missing marks always invalidate."""
        self._position(intent)
        if intent.reason is ExitReason.MISSING_DATA_INVALIDATION:
            return self._close(intent, None)
        return self._close(intent, self._fill(intent, fill_bar))
