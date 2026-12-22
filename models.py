"""Shared domain contracts for the NIFTY intraday ATM long straddle bot.

Owned by Antigravity. Imported by ``strategy/``, ``data/``, ``risk/``, ``execution/``,
``engine/``, and ``tests/``.

Key invariants enforced at the type boundary:
- All timestamps are timezone-aware in ``Asia/Kolkata`` (IST).
- All monetary values, strikes, tick sizes, and indicator thresholds use ``Decimal``.
- Candle timestamps represent bar open/start times; ``close_time`` gives bar completion.
- Option baskets always buy equal lot counts of CE and PE sharing the same underlying,
  strike, expiry, lot size, and tick size.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
ZERO = Decimal("0")


def ensure_ist(value: datetime, field_name: str = "timestamp") -> datetime:
    """Validate that a datetime is timezone-aware and normalize it to Asia/Kolkata."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware (Asia/Kolkata), got naive {value!r}")
    return value.astimezone(IST)


def require_decimal(value: object, field_name: str) -> Decimal:
    """Validate that a numeric domain value is a finite Decimal (rejects float)."""
    if not isinstance(value, Decimal):
        raise TypeError(f"{field_name} must be Decimal, got {type(value).__name__}")
    if not value.is_finite():
        raise ValueError(f"{field_name} must be finite, got {value!r}")
    return value


def require_positive_decimal(value: object, field_name: str) -> Decimal:
    """Validate a finite Decimal strictly greater than zero."""
    dec = require_decimal(value, field_name)
    if dec <= ZERO:
        raise ValueError(f"{field_name} must be > 0, got {dec}")
    return dec


def require_non_negative_decimal(value: object, field_name: str) -> Decimal:
    """Validate a finite Decimal greater than or equal to zero."""
    dec = require_decimal(value, field_name)
    if dec < ZERO:
        raise ValueError(f"{field_name} must be >= 0, got {dec}")
    return dec


class Timeframe(str, Enum):
    """Supported OHLCV bar intervals."""

    M1 = "1m"
    M5 = "5m"

    @property
    def minutes(self) -> int:
        """Interval duration in minutes."""
        return 1 if self is Timeframe.M1 else 5

    @property
    def delta(self) -> timedelta:
        """Interval duration as a timedelta."""
        return timedelta(minutes=self.minutes)


class OptionType(str, Enum):
    """Option contract right."""

    CE = "CE"
    PE = "PE"


class OrderSide(str, Enum):
    """Order direction."""

    BUY = "BUY"
    SELL = "SELL"


class ExecutionMode(str, Enum):
    """Execution environment."""

    BACKTEST = "backtest"
    PAPER = "paper"
    LIVE = "live"


class RiskMode(str, Enum):
    """Basket stop/target sizing mode."""

    FIXED_INR = "fixed_inr"
    PREMIUM_PCT = "premium_pct"


class BasketNumber(int, Enum):
    """Intraday basket sequence number (max 2 per day)."""

    FIRST = 1
    SECOND = 2


class EntryReason(str, Enum):
    """Strategy setup that triggered a basket intent."""

    BASKET1_BULLISH_EXPANSION = "basket1_bullish_expansion"
    BASKET1_BEARISH_EXPANSION = "basket1_bearish_expansion"
    BASKET2_BULLISH_CONTINUATION = "basket2_bullish_continuation"
    BASKET2_BEARISH_CONTINUATION = "basket2_bearish_continuation"


class ExitReason(str, Enum):
    """Reason a basket was exited or invalidated."""

    BASKET_STOP_LOSS = "basket_stop_loss"
    BASKET_TAKE_PROFIT = "basket_take_profit"
    MAX_HOLDING_TIME = "max_holding_time"
    EOD_SQUARE_OFF = "eod_square_off"
    DAILY_LOSS_LIMIT = "daily_loss_limit"
    DAILY_PROFIT_TARGET = "daily_profit_target"
    POST_TARGET_PROFIT_FLOOR = "post_target_profit_floor"
    ACCOUNT_DRAWDOWN = "account_drawdown"
    INCOMPLETE_FILL_SHUTDOWN = "incomplete_fill_shutdown"
    MISSING_DATA_INVALIDATION = "missing_data_invalidation"


class ShutdownReason(str, Enum):
    """Reason trading was locked for the session or persistently."""

    DAILY_LOSS_LIMIT = "daily_loss_limit"
    POST_TARGET_PROFIT_FLOOR = "post_target_profit_floor"
    ACCOUNT_DRAWDOWN = "account_drawdown"
    INCOMPLETE_FILL_RECONCILIATION = "incomplete_fill_reconciliation"
    MAX_BASKETS_REACHED = "max_baskets_reached"
    EOD_SESSION_END = "eod_session_end"


@dataclass(frozen=True)
class Candle:
    """Completed OHLCV bar whose ``timestamp`` marks the bar start in Asia/Kolkata."""

    symbol: str
    timeframe: Timeframe
    timestamp: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int = 0
    open_interest: int | None = None

    def __post_init__(self) -> None:
        if not self.symbol.strip():
            raise ValueError("symbol must be non-empty")
        ist_ts = ensure_ist(self.timestamp, "timestamp")
        object.__setattr__(self, "timestamp", ist_ts)

        open_px = require_non_negative_decimal(self.open, "open")
        high_px = require_non_negative_decimal(self.high, "high")
        low_px = require_non_negative_decimal(self.low, "low")
        close_px = require_non_negative_decimal(self.close, "close")

        if high_px < max(open_px, close_px):
            raise ValueError(f"high ({high_px}) < max(open={open_px}, close={close_px})")
        if low_px > min(open_px, close_px):
            raise ValueError(f"low ({low_px}) > min(open={open_px}, close={close_px})")
        if self.volume < 0:
            raise ValueError(f"volume must be >= 0, got {self.volume}")
        if self.open_interest is not None and self.open_interest < 0:
            raise ValueError(f"open_interest must be >= 0, got {self.open_interest}")

    @property
    def close_time(self) -> datetime:
        """Timestamp when this candle finishes forming."""
        return self.timestamp + self.timeframe.delta

    @property
    def session_date(self) -> date:
        """Trading date of this bar in Asia/Kolkata."""
        return self.timestamp.date()


@dataclass(frozen=True)
class SynchronizedMinuteBar:
    """Aligned 1-minute market snapshot across spot and frozen option legs.

    Missing legs remain ``None`` and must never be forward-filled.
    """

    timestamp: datetime
    spot: Candle | None = None
    ce: Candle | None = None
    pe: Candle | None = None

    def __post_init__(self) -> None:
        ist_ts = ensure_ist(self.timestamp, "timestamp")
        object.__setattr__(self, "timestamp", ist_ts)
        for name, bar in (("spot", self.spot), ("ce", self.ce), ("pe", self.pe)):
            if bar is not None:
                if bar.timeframe is not Timeframe.M1:
                    raise ValueError(f"{name} bar must have Timeframe.M1, got {bar.timeframe}")
                if bar.timestamp != ist_ts:
                    raise ValueError(
                        f"{name} timestamp {bar.timestamp} does not match synchronized {ist_ts}"
                    )

    @property
    def has_both_legs(self) -> bool:
        """True if both CE and PE 1-minute candles are present."""
        return self.ce is not None and self.pe is not None

    @property
    def is_complete(self) -> bool:
        """True if spot, CE, and PE candles are all present."""
        return self.spot is not None and self.has_both_legs


@dataclass(frozen=True)
class OptionContract:
    """Date-effective option contract specification."""

    contract_id: str
    underlying: str
    expiry: date
    strike: Decimal
    option_type: OptionType
    lot_size: int
    tick_size: Decimal
    effective_date: date

    def __post_init__(self) -> None:
        if not self.contract_id.strip():
            raise ValueError("contract_id must be non-empty")
        if not self.underlying.strip():
            raise ValueError("underlying must be non-empty")
        require_positive_decimal(self.strike, "strike")
        require_positive_decimal(self.tick_size, "tick_size")
        if self.lot_size <= 0:
            raise ValueError(f"lot_size must be > 0, got {self.lot_size}")
        if self.effective_date > self.expiry:
            raise ValueError(
                f"effective_date ({self.effective_date}) cannot be after expiry ({self.expiry})"
            )


@dataclass(frozen=True)
class StraddlePair:
    """Matched ATM CE and PE contracts sharing strike, expiry, and contract metadata."""

    ce: OptionContract
    pe: OptionContract

    def __post_init__(self) -> None:
        if self.ce.option_type is not OptionType.CE:
            raise ValueError(f"ce.option_type must be CE, got {self.ce.option_type}")
        if self.pe.option_type is not OptionType.PE:
            raise ValueError(f"pe.option_type must be PE, got {self.pe.option_type}")
        if self.ce.contract_id == self.pe.contract_id:
            raise ValueError("ce and pe contract_id must differ")
        if self.ce.underlying != self.pe.underlying:
            raise ValueError("ce and pe underlying must match")
        if self.ce.expiry != self.pe.expiry:
            raise ValueError("ce and pe expiry must match")
        if self.ce.strike != self.pe.strike:
            raise ValueError("ce and pe strike must match")
        if self.ce.lot_size != self.pe.lot_size:
            raise ValueError("ce and pe lot_size must match")
        if self.ce.tick_size != self.pe.tick_size:
            raise ValueError("ce and pe tick_size must match")
        if self.ce.effective_date != self.pe.effective_date:
            raise ValueError("ce and pe effective_date must match")

    @property
    def strike(self) -> Decimal:
        """Common strike price."""
        return self.ce.strike

    @property
    def expiry(self) -> date:
        """Common expiry date."""
        return self.ce.expiry

    @property
    def lot_size(self) -> int:
        """Common per-lot quantity."""
        return self.ce.lot_size

    @property
    def tick_size(self) -> Decimal:
        """Common minimum price increment."""
        return self.ce.tick_size


@dataclass(frozen=True)
class OpeningRange:
    """Frozen intraday opening range from 09:15–09:30."""

    session_date: date
    high: Decimal
    low: Decimal
    frozen_at: datetime

    def __post_init__(self) -> None:
        high_px = require_positive_decimal(self.high, "high")
        low_px = require_positive_decimal(self.low, "low")
        if high_px < low_px:
            raise ValueError(f"OpeningRange high ({high_px}) < low ({low_px})")
        ist_ts = ensure_ist(self.frozen_at, "frozen_at")
        object.__setattr__(self, "frozen_at", ist_ts)


@dataclass(frozen=True)
class IndicatorSnapshot:
    """5-minute spot indicator state at a completed candle."""

    timestamp: datetime
    close_time: datetime
    close: Decimal
    true_range: Decimal
    ema20: Decimal | None
    ema50: Decimal | None
    atr14: Decimal | None
    adx14: Decimal | None
    completed_warmup_candles: int
    is_warmed_up: bool

    def __post_init__(self) -> None:
        ist_ts = ensure_ist(self.timestamp, "timestamp")
        ist_close = ensure_ist(self.close_time, "close_time")
        if ist_close <= ist_ts:
            raise ValueError("close_time must be after timestamp")
        object.__setattr__(self, "timestamp", ist_ts)
        object.__setattr__(self, "close_time", ist_close)
        require_positive_decimal(self.close, "close")
        require_non_negative_decimal(self.true_range, "true_range")
        for field_name, val in (
            ("ema20", self.ema20),
            ("ema50", self.ema50),
            ("atr14", self.atr14),
            ("adx14", self.adx14),
        ):
            if val is not None:
                require_non_negative_decimal(val, field_name)
        if self.completed_warmup_candles < 0:
            raise ValueError("completed_warmup_candles must be >= 0")


@dataclass(frozen=True)
class BasketIntent:
    """Intent to buy an ATM long straddle basket (both legs together)."""

    intent_id: str
    basket_number: BasketNumber
    ce_contract_id: str
    pe_contract_id: str
    ce_contract: OptionContract
    pe_contract: OptionContract
    lots: int
    quantity_per_leg: int
    entry_reason: EntryReason
    decision_time: datetime
    spot_price_at_signal: Decimal
    side: OrderSide = OrderSide.BUY
    planned_risk_inr: Decimal | None = None
    planned_target_inr: Decimal | None = None

    def __post_init__(self) -> None:
        if not self.intent_id.strip():
            raise ValueError("intent_id must be non-empty")
        if self.side is not OrderSide.BUY:
            raise ValueError("BasketIntent only allows BUY-to-open straddle entries")
        if self.ce_contract_id != self.ce_contract.contract_id:
            raise ValueError("ce_contract_id must match ce_contract.contract_id")
        if self.pe_contract_id != self.pe_contract.contract_id:
            raise ValueError("pe_contract_id must match pe_contract.contract_id")
        StraddlePair(ce=self.ce_contract, pe=self.pe_contract)
        if self.lots <= 0:
            raise ValueError(f"lots must be > 0, got {self.lots}")
        expected_qty = self.lots * self.ce_contract.lot_size
        if self.quantity_per_leg != expected_qty:
            raise ValueError(
                f"quantity_per_leg ({self.quantity_per_leg}) != lots * lot_size ({expected_qty})"
            )
        ist_dt = ensure_ist(self.decision_time, "decision_time")
        object.__setattr__(self, "decision_time", ist_dt)
        require_positive_decimal(self.spot_price_at_signal, "spot_price_at_signal")
        if self.planned_risk_inr is not None:
            require_positive_decimal(self.planned_risk_inr, "planned_risk_inr")
        if self.planned_target_inr is not None:
            require_positive_decimal(self.planned_target_inr, "planned_target_inr")


@dataclass(frozen=True)
class ExitIntent:
    """Intent to close both legs of an open basket simultaneously."""

    basket_id: str
    reason: ExitReason
    decision_time: datetime
    ce_contract_id: str
    pe_contract_id: str
    lots: int
    quantity_per_leg: int
    side: OrderSide = OrderSide.SELL
    trigger_detail: str = ""

    def __post_init__(self) -> None:
        if not self.basket_id.strip():
            raise ValueError("basket_id must be non-empty")
        if self.side is not OrderSide.SELL:
            raise ValueError("ExitIntent side must be SELL")
        if not self.ce_contract_id.strip() or not self.pe_contract_id.strip():
            raise ValueError("ce_contract_id and pe_contract_id must be non-empty")
        if self.ce_contract_id == self.pe_contract_id:
            raise ValueError("ce_contract_id and pe_contract_id must differ")
        if self.lots <= 0 or self.quantity_per_leg <= 0:
            raise ValueError("lots and quantity_per_leg must be > 0")
        ist_dt = ensure_ist(self.decision_time, "decision_time")
        object.__setattr__(self, "decision_time", ist_dt)


@dataclass(frozen=True)
class CostBreakdown:
    """Itemized transaction costs for a leg or basket.

    ``statutory_and_brokerage`` excludes slippage so callers never double-count
    slippage already reflected in ``LegFill.fill_price``.
    """

    brokerage: Decimal = ZERO
    stt: Decimal = ZERO
    exchange_charges: Decimal = ZERO
    gst: Decimal = ZERO
    stamp_duty: Decimal = ZERO
    sebi_fees: Decimal = ZERO
    other_charges: Decimal = ZERO
    slippage: Decimal = ZERO

    def __post_init__(self) -> None:
        for field_name in (
            "brokerage",
            "stt",
            "exchange_charges",
            "gst",
            "stamp_duty",
            "sebi_fees",
            "other_charges",
            "slippage",
        ):
            require_non_negative_decimal(getattr(self, field_name), field_name)

    @property
    def statutory_and_brokerage(self) -> Decimal:
        """All explicit brokerage, tax, and exchange levies excluding slippage."""
        return (
            self.brokerage
            + self.stt
            + self.exchange_charges
            + self.gst
            + self.stamp_duty
            + self.sebi_fees
            + self.other_charges
        )

    @property
    def total_with_slippage(self) -> Decimal:
        """Combined brokerage, taxes, and modeled slippage."""
        return self.statutory_and_brokerage + self.slippage

    def __add__(self, other: CostBreakdown) -> CostBreakdown:
        if not isinstance(other, CostBreakdown):
            return NotImplemented
        return CostBreakdown(
            brokerage=self.brokerage + other.brokerage,
            stt=self.stt + other.stt,
            exchange_charges=self.exchange_charges + other.exchange_charges,
            gst=self.gst + other.gst,
            stamp_duty=self.stamp_duty + other.stamp_duty,
            sebi_fees=self.sebi_fees + other.sebi_fees,
            other_charges=self.other_charges + other.other_charges,
            slippage=self.slippage + other.slippage,
        )


@dataclass(frozen=True)
class LegFill:
    """Executed or modeled fill for one option leg."""

    contract: OptionContract
    side: OrderSide
    lots: int
    quantity: int
    reference_price: Decimal
    fill_price: Decimal
    slippage_per_unit: Decimal
    charges: CostBreakdown
    fill_time: datetime
    order_id: str
    stream_id: str

    def __post_init__(self) -> None:
        if self.lots <= 0:
            raise ValueError(f"lots must be > 0, got {self.lots}")
        expected_qty = self.lots * self.contract.lot_size
        if self.quantity != expected_qty:
            raise ValueError(f"quantity ({self.quantity}) != lots * lot_size ({expected_qty})")
        require_non_negative_decimal(self.reference_price, "reference_price")
        require_non_negative_decimal(self.fill_price, "fill_price")
        require_non_negative_decimal(self.slippage_per_unit, "slippage_per_unit")
        ist_dt = ensure_ist(self.fill_time, "fill_time")
        object.__setattr__(self, "fill_time", ist_dt)
        if not self.order_id.strip():
            raise ValueError("order_id must be non-empty")
        if not self.stream_id.strip():
            raise ValueError("stream_id must be non-empty")

    @property
    def gross_value(self) -> Decimal:
        """Notional premium at executed ``fill_price``."""
        return self.fill_price * Decimal(self.quantity)

    @property
    def reference_value(self) -> Decimal:
        """Notional premium at unslipped ``reference_price``."""
        return self.reference_price * Decimal(self.quantity)


@dataclass(frozen=True)
class BasketFill:
    """Reconciled two-leg multi-leg fill (or partial failure requiring shutdown)."""

    basket_id: str
    stream_id: str
    side: OrderSide
    ce_fill: LegFill | None
    pe_fill: LegFill | None
    is_complete: bool
    reconciliation_note: str = ""

    def __post_init__(self) -> None:
        if not self.basket_id.strip():
            raise ValueError("basket_id must be non-empty")
        if not self.stream_id.strip():
            raise ValueError("stream_id must be non-empty")
        if self.ce_fill is not None:
            if self.ce_fill.contract.option_type is not OptionType.CE:
                raise ValueError("ce_fill contract must be CE")
            if self.ce_fill.side is not self.side:
                raise ValueError("ce_fill side must match BasketFill.side")
            if self.ce_fill.stream_id != self.stream_id:
                raise ValueError("ce_fill stream_id must match BasketFill.stream_id")
        if self.pe_fill is not None:
            if self.pe_fill.contract.option_type is not OptionType.PE:
                raise ValueError("pe_fill contract must be PE")
            if self.pe_fill.side is not self.side:
                raise ValueError("pe_fill side must match BasketFill.side")
            if self.pe_fill.stream_id != self.stream_id:
                raise ValueError("pe_fill stream_id must match BasketFill.stream_id")
        if self.is_complete:
            if self.ce_fill is None or self.pe_fill is None:
                raise ValueError("Complete BasketFill requires both ce_fill and pe_fill")
            StraddlePair(ce=self.ce_fill.contract, pe=self.pe_fill.contract)
            if self.ce_fill.lots != self.pe_fill.lots:
                raise ValueError("Complete BasketFill legs must have equal lot counts")
            if self.ce_fill.quantity != self.pe_fill.quantity:
                raise ValueError("Complete BasketFill legs must have equal quantities")

    @property
    def combined_charges(self) -> CostBreakdown:
        """Sum of charges across filled legs."""
        total = CostBreakdown()
        if self.ce_fill is not None:
            total = total + self.ce_fill.charges
        if self.pe_fill is not None:
            total = total + self.pe_fill.charges
        return total

    @property
    def fill_time(self) -> datetime:
        """Completion timestamp across filled legs."""
        times = [leg.fill_time for leg in (self.ce_fill, self.pe_fill) if leg is not None]
        if not times:
            raise ValueError("BasketFill has no leg fills")
        return max(times)

    @property
    def total_gross_value(self) -> Decimal:
        """Combined notional premium at actual fill prices."""
        total = ZERO
        if self.ce_fill is not None:
            total += self.ce_fill.gross_value
        if self.pe_fill is not None:
            total += self.pe_fill.gross_value
        return total


@dataclass(frozen=True)
class OpenBasketPosition:
    """Active long straddle position with frozen CE and PE contracts."""

    basket_id: str
    basket_number: BasketNumber
    ce_contract: OptionContract
    pe_contract: OptionContract
    lots: int
    quantity_per_leg: int
    entry_reason: EntryReason
    entry_decision_time: datetime
    entry_fill: BasketFill
    planned_risk_inr: Decimal
    planned_target_inr: Decimal
    max_holding_deadline: datetime
    entry_cash_outflow_inr: Decimal

    def __post_init__(self) -> None:
        if not self.basket_id.strip():
            raise ValueError("basket_id must be non-empty")
        StraddlePair(ce=self.ce_contract, pe=self.pe_contract)
        if self.lots <= 0:
            raise ValueError("lots must be > 0")
        expected_qty = self.lots * self.ce_contract.lot_size
        if self.quantity_per_leg != expected_qty:
            raise ValueError("quantity_per_leg mismatch")
        if not self.entry_fill.is_complete or self.entry_fill.side is not OrderSide.BUY:
            raise ValueError("OpenBasketPosition requires a complete BUY entry_fill")
        assert self.entry_fill.ce_fill is not None and self.entry_fill.pe_fill is not None
        if self.entry_fill.ce_fill.contract.contract_id != self.ce_contract.contract_id:
            raise ValueError("entry_fill CE contract does not match frozen ce_contract")
        if self.entry_fill.pe_fill.contract.contract_id != self.pe_contract.contract_id:
            raise ValueError("entry_fill PE contract does not match frozen pe_contract")
        if self.entry_fill.ce_fill.lots != self.lots:
            raise ValueError("entry_fill lots must match position lots")
        ist_decision = ensure_ist(self.entry_decision_time, "entry_decision_time")
        ist_deadline = ensure_ist(self.max_holding_deadline, "max_holding_deadline")
        if ist_deadline <= self.entry_fill.fill_time:
            raise ValueError("max_holding_deadline must be after entry_fill.fill_time")
        object.__setattr__(self, "entry_decision_time", ist_decision)
        object.__setattr__(self, "max_holding_deadline", ist_deadline)
        require_positive_decimal(self.planned_risk_inr, "planned_risk_inr")
        require_positive_decimal(self.planned_target_inr, "planned_target_inr")
        require_positive_decimal(self.entry_cash_outflow_inr, "entry_cash_outflow_inr")

    @property
    def entry_fill_time(self) -> datetime:
        """Timestamp when both entry legs completed."""
        return self.entry_fill.fill_time

    def estimate_net_pnl(
        self,
        ce_liquidation_price: Decimal,
        pe_liquidation_price: Decimal,
        estimated_exit_statutory_and_brokerage: Decimal,
    ) -> Decimal:
        """Calculate estimated net liquidation P&L without double-counting slippage.

        ``ce_liquidation_price`` and ``pe_liquidation_price`` must already be adjusted
        for estimated exit slippage (just as ``entry_fill.*.fill_price`` already includes
        entry slippage), so only ``statutory_and_brokerage`` entry + exit charges are
        subtracted explicitly.
        """
        require_non_negative_decimal(ce_liquidation_price, "ce_liquidation_price")
        require_non_negative_decimal(pe_liquidation_price, "pe_liquidation_price")
        require_non_negative_decimal(
            estimated_exit_statutory_and_brokerage,
            "estimated_exit_statutory_and_brokerage",
        )
        assert self.entry_fill.ce_fill is not None and self.entry_fill.pe_fill is not None
        ce_diff = ce_liquidation_price - self.entry_fill.ce_fill.fill_price
        pe_diff = pe_liquidation_price - self.entry_fill.pe_fill.fill_price
        gross_exec_pnl = Decimal(self.quantity_per_leg) * (ce_diff + pe_diff)
        entry_charges = self.entry_fill.combined_charges.statutory_and_brokerage
        return gross_exec_pnl - entry_charges - estimated_exit_statutory_and_brokerage


@dataclass(frozen=True)
class ClosedBasketResult:
    """Completed or data-invalidated basket outcome."""

    position: OpenBasketPosition
    exit_reason: ExitReason
    exit_decision_time: datetime
    exit_fill: BasketFill | None
    gross_execution_pnl_inr: Decimal
    non_slippage_costs_inr: Decimal
    total_slippage_inr: Decimal
    net_pnl_inr: Decimal
    data_valid: bool = True
    invalidation_reason: str | None = None

    def __post_init__(self) -> None:
        ist_decision = ensure_ist(self.exit_decision_time, "exit_decision_time")
        object.__setattr__(self, "exit_decision_time", ist_decision)
        require_decimal(self.gross_execution_pnl_inr, "gross_execution_pnl_inr")
        require_non_negative_decimal(self.non_slippage_costs_inr, "non_slippage_costs_inr")
        require_non_negative_decimal(self.total_slippage_inr, "total_slippage_inr")
        require_decimal(self.net_pnl_inr, "net_pnl_inr")
        if self.data_valid:
            if self.exit_fill is None or not self.exit_fill.is_complete:
                raise ValueError("Valid ClosedBasketResult requires a complete exit_fill")
            if self.exit_fill.side is not OrderSide.SELL:
                raise ValueError("exit_fill side must be SELL")
            expected_net = self.gross_execution_pnl_inr - self.non_slippage_costs_inr
            if self.net_pnl_inr != expected_net:
                raise ValueError(
                    f"net_pnl_inr ({self.net_pnl_inr}) != "
                    f"gross_execution_pnl_inr - non_slippage_costs_inr ({expected_net})"
                )
        elif not self.invalidation_reason:
            raise ValueError("Invalidated ClosedBasketResult requires invalidation_reason")


@dataclass(frozen=True)
class StrategyConfig:
    """Immutable configuration matching SPEC.md Section 3 defaults."""

    starting_capital_inr: Decimal
    execution_mode: ExecutionMode = ExecutionMode.BACKTEST
    risk_mode: RiskMode = RiskMode.FIXED_INR

    # Lot allocation
    first_basket_lots: int = 2
    second_basket_lots: int = 1
    min_expiry_sessions_after_today: int = 2

    # Indicators & warmup
    warmup_candles: int = 250
    ema_fast_period: int = 20
    ema_slow_period: int = 50
    atr_period: int = 14
    adx_period: int = 14

    # Intraday session times (Asia/Kolkata)
    opening_range_start: time = time(9, 15)
    opening_range_end: time = time(9, 30)
    first_entry_start: time = time(9, 35)
    first_entry_end: time = time(11, 0)
    second_entry_cutoff: time = time(14, 0)
    second_entry_cooldown_minutes: int = 15

    # Fixed-rupee risk mode
    first_basket_risk_inr: Decimal = Decimal("1500")
    second_basket_risk_inr: Decimal = Decimal("750")
    reward_multiple: Decimal = Decimal("2")

    # Percentage risk mode
    basket_stop_pct: Decimal = Decimal("0.10")
    basket_target_pct: Decimal = Decimal("0.20")

    # Daily & account controls
    daily_loss_limit_inr: Decimal = Decimal("1500")
    daily_profit_target_inr: Decimal = Decimal("3000")
    post_target_profit_floor_inr: Decimal = Decimal("1500")
    allow_second_after_target: bool = True
    max_baskets_per_day: int = 2
    max_holding_minutes: int = 60
    square_off_trigger_time: time = time(15, 14)
    square_off_time: time = time(15, 15)
    max_account_drawdown_pct: Decimal = Decimal("0.25")

    # Execution & cost model
    brokerage_per_leg_order_inr: Decimal = Decimal("20")
    slippage_pct: Decimal = Decimal("0.0025")
    slippage_multiplier: Decimal = Decimal("1")

    def __post_init__(self) -> None:
        require_positive_decimal(self.starting_capital_inr, "starting_capital_inr")
        if self.first_basket_lots <= 0 or self.second_basket_lots <= 0:
            raise ValueError("Basket lots must be > 0")
        if self.min_expiry_sessions_after_today < 1:
            raise ValueError("min_expiry_sessions_after_today must be >= 1")
        if self.warmup_candles < self.ema_slow_period:
            raise ValueError("warmup_candles must be >= ema_slow_period")
        if self.max_baskets_per_day not in (1, 2):
            raise ValueError("max_baskets_per_day must be 1 or 2")
        if self.max_holding_minutes <= 0:
            raise ValueError("max_holding_minutes must be > 0")
        if self.second_entry_cooldown_minutes < 0:
            raise ValueError("second_entry_cooldown_minutes must be >= 0")

        require_positive_decimal(self.first_basket_risk_inr, "first_basket_risk_inr")
        require_positive_decimal(self.second_basket_risk_inr, "second_basket_risk_inr")
        require_positive_decimal(self.reward_multiple, "reward_multiple")
        require_positive_decimal(self.basket_stop_pct, "basket_stop_pct")
        require_positive_decimal(self.basket_target_pct, "basket_target_pct")
        require_positive_decimal(self.daily_loss_limit_inr, "daily_loss_limit_inr")
        require_positive_decimal(self.daily_profit_target_inr, "daily_profit_target_inr")
        require_non_negative_decimal(
            self.post_target_profit_floor_inr,
            "post_target_profit_floor_inr",
        )
        if self.post_target_profit_floor_inr >= self.daily_profit_target_inr:
            raise ValueError("post_target_profit_floor_inr must be < daily_profit_target_inr")
        require_positive_decimal(self.max_account_drawdown_pct, "max_account_drawdown_pct")
        if self.max_account_drawdown_pct >= Decimal("1"):
            raise ValueError("max_account_drawdown_pct must be < 1")
        require_non_negative_decimal(
            self.brokerage_per_leg_order_inr,
            "brokerage_per_leg_order_inr",
        )
        require_non_negative_decimal(self.slippage_pct, "slippage_pct")
        require_positive_decimal(self.slippage_multiplier, "slippage_multiplier")
        if self.square_off_trigger_time >= self.square_off_time:
            raise ValueError("square_off_trigger_time must precede square_off_time")


@dataclass
class DailySessionState:
    """Mutable intraday trading and risk state for a single session date."""

    session_date: date
    opening_range: OpeningRange | None = None
    open_basket: OpenBasketPosition | None = None
    closed_baskets: list[ClosedBasketResult] = field(default_factory=list)
    baskets_entered: int = 0
    last_exit_time: datetime | None = None
    daily_target_hit: bool = False
    session_locked: bool = False
    lock_reason: ShutdownReason | None = None
    realized_pnl_inr: Decimal = ZERO

    def current_daily_pnl(self, unrealized_net_pnl: Decimal = ZERO) -> Decimal:
        """Combined realized P&L and open basket net liquidation P&L."""
        require_decimal(unrealized_net_pnl, "unrealized_net_pnl")
        return self.realized_pnl_inr + unrealized_net_pnl

    def remaining_risk_budget(self, config: StrategyConfig) -> Decimal:
        """Maximum planned net loss permitted for a new entry under current daily state."""
        if self.session_locked:
            return ZERO
        if self.daily_target_hit:
            if not config.allow_second_after_target:
                return ZERO
            return max(ZERO, self.realized_pnl_inr - config.post_target_profit_floor_inr)
        return max(ZERO, self.realized_pnl_inr + config.daily_loss_limit_inr)


@dataclass
class AccountState:
    """Persistent account equity, cash, high-water mark, and drawdown shutdown state."""

    starting_capital_inr: Decimal
    available_cash_inr: Decimal
    equity_inr: Decimal
    high_water_mark_inr: Decimal
    account_shutdown: bool = False
    shutdown_reason: ShutdownReason | None = None
    shutdown_at: datetime | None = None

    def __post_init__(self) -> None:
        require_positive_decimal(self.starting_capital_inr, "starting_capital_inr")
        require_non_negative_decimal(self.available_cash_inr, "available_cash_inr")
        require_decimal(self.equity_inr, "equity_inr")
        require_positive_decimal(self.high_water_mark_inr, "high_water_mark_inr")
        if self.shutdown_at is not None:
            self.shutdown_at = ensure_ist(self.shutdown_at, "shutdown_at")

    @classmethod
    def initialize(cls, starting_capital_inr: Decimal) -> AccountState:
        """Create initial account state from starting capital."""
        cap = require_positive_decimal(starting_capital_inr, "starting_capital_inr")
        return cls(
            starting_capital_inr=cap,
            available_cash_inr=cap,
            equity_inr=cap,
            high_water_mark_inr=cap,
        )

    @property
    def drawdown_inr(self) -> Decimal:
        """Current rupee drawdown from running high-water mark."""
        return max(ZERO, self.high_water_mark_inr - self.equity_inr)

    @property
    def drawdown_pct(self) -> Decimal:
        """Current fractional drawdown from running high-water mark."""
        return self.drawdown_inr / self.high_water_mark_inr
