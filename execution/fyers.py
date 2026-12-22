"""Native FYERS two-leg intraday IOC orders, with independent fill reconciliation."""

from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from hashlib import blake2s
from time import sleep

from execution.session import Intent, Session, basket_id, modeled_fill
from execution.transport import FyersTransport, Payload
from models import (
    IST,
    ZERO,
    BasketFill,
    BasketIntent,
    ClosedBasketResult,
    DailySessionState,
    ExecutionMode,
    LegFill,
    OrderSide,
    StrategyConfig,
    require_positive_decimal,
)
from risk import RiskManager, leg_charges
from strategy.v2 import StrategyV2Config

_TERMINAL = (1, 2, 5)  # cancelled, traded, rejected


class _Mismatch(ValueError):
    """A local diagnostic safe to return without exposing broker response data."""


@dataclass(frozen=True)
class ExecutionResult:
    """A failed reconciliation always requires shutdown, even after successful cleanup."""

    fill: BasketFill | None = None
    closed: ClosedBasketResult | None = None
    rejection: str | None = None
    shutdown_required: bool = False
    recovery_errors: tuple[str, ...] = ()


def _payload(quote: BasketFill) -> Payload:
    """Use the modeled adverse prices as marketable limits and bind one tag to both legs."""
    key = f"{quote.stream_id}|{quote.basket_id}|{quote.side.value}"
    tag = "B" + blake2s(key.encode(), digest_size=6).hexdigest()
    legs = {}
    for index, leg in enumerate((quote.ce_fill, quote.pe_fill), 1):
        assert leg is not None
        legs[f"leg{index}"] = {
            "symbol": leg.contract.contract_id,
            "qty": leg.quantity,
            "side": 1 if leg.side is OrderSide.BUY else -1,
            "type": 1,
            "limitPrice": require_positive_decimal(leg.fill_price, "limitPrice"),
        }
    return {
        "orderTag": tag,
        "productType": "INTRADAY",
        "offlineOrder": False,
        "orderType": "2L",
        "validity": "IOC",
        "legs": legs,
    }


def _rows(response: Payload, key: str) -> list[Payload]:
    if response.get("s") != "ok" or not isinstance(response.get(key), list):
        raise _Mismatch(f"Unavailable {key}")
    return response[key]


def _orders(transport: FyersTransport, tag: str, parent: str) -> list[Payload]:
    # FYERS prefixes user-supplied tags with "1:". Also find pending children
    # whose tag is missing or inconsistent, so they can still be cancelled.
    return [
        row
        for row in _rows(transport.orderbook(), "orderBook")
        if row.get("orderTag") in (tag, f"1:{tag}")
        or (parent and parent in (row.get("id"), row.get("parentId")))
    ]


def _live_leg(config: StrategyConfig, leg: LegFill, row: Payload, tag: str) -> LegFill:
    # Native FYERS rows echo the shared orderTag, not our full stream_id.
    # A transport that also supplies the original ID must agree with the tag.
    buy = leg.side is OrderSide.BUY
    if (
        row.get("orderTag") not in (tag, f"1:{tag}")
        or row.get("stream_id", leg.stream_id) != leg.stream_id
        or row.get("streamId", leg.stream_id) != leg.stream_id
        or row["productType"] != "INTRADAY"
        or row.get("orderValidity", "IOC") != "IOC"
        or row.get("type", 1) != 1
        or row["side"] != (1 if buy else -1)
        or row["status"] != 2
        or row["qty"] != leg.quantity
        or row["filledQty"] != leg.quantity
        or row["remainingQuantity"] != 0
    ):
        raise _Mismatch("Unreconciled IOC leg")
    # The order book reports a weighted average, which need not be on a single tick.
    price = require_positive_decimal(Decimal(str(row["tradedPrice"])), "tradedPrice")
    if (buy and price > leg.fill_price) or (not buy and price < leg.fill_price):
        raise _Mismatch("Trade outside submitted limit")
    when = datetime.strptime(row["orderDateTime"], "%d-%b-%Y %H:%M:%S").replace(tzinfo=IST)
    slip = max(ZERO, price - leg.reference_price if buy else leg.reference_price - price)
    charges = leg_charges(
        config, when.date(), leg.side, price * leg.quantity, slippage_inr=slip * leg.quantity
    )
    return replace(
        leg,
        order_id=row["id"],
        fill_price=price,
        slippage_per_unit=slip,
        fill_time=when,
        charges=charges,
    )


def _reconcile(
    config: StrategyConfig,
    quote: BasketFill,
    rows: list[Payload],
    tag: str,
    parent: str,
) -> BasketFill:
    if (
        len(rows) != 2
        or any(row.get("parentId") and row["parentId"] != parent for row in rows)
        or rows[0]["id"] == rows[1]["id"]
        or not rows[0].get("exchOrdId")
        or rows[0]["exchOrdId"] != rows[1]["exchOrdId"]
    ):
        raise _Mismatch("Expected two distinct legs on a single exchange order")
    by_symbol = {row["symbol"]: row for row in rows}
    ce, pe = quote.ce_fill, quote.pe_fill
    assert ce is not None and pe is not None
    if by_symbol.keys() != {ce.contract.contract_id, pe.contract.contract_id}:
        raise _Mismatch("Unexpected or duplicate filled contract")
    return replace(
        quote,
        ce_fill=_live_leg(config, ce, by_symbol[ce.contract.contract_id], tag),
        pe_fill=_live_leg(config, pe, by_symbol[pe.contract.contract_id], tag),
    )


def _positions(transport: FyersTransport) -> dict[str, int]:
    result = {}
    for row in _rows(transport.positions(), "netPositions"):
        if row["productType"] == "INTRADAY":
            if type(row["netQty"]) is not int or row["symbol"] in result:
                raise _Mismatch("Invalid intraday position snapshot")
            result[row["symbol"]] = row["netQty"]
    return result


def _recover(
    transport: FyersTransport,
    intent: Intent,
    tag: str,
    parent: str,
    rows: list[Payload],
    before: dict[str, int],
) -> tuple[str, ...]:
    """Cancel before flattening. Never counter-trade a guessed quantity or exit the account."""
    errors = []
    symbols = {intent.ce_contract_id, intent.pe_contract_id}
    try:
        rows = rows + _orders(transport, tag, parent)
    except Exception:
        errors.append("order book unavailable")
    orders = {}
    for row in rows:
        oid = row.get("id")
        if isinstance(oid, str) and oid.strip():
            orders[oid] = row
        else:
            errors.append("missing order ID")
    pending = {oid for oid, row in orders.items() if row.get("status") not in _TERMINAL}
    if parent and len(orders) < 2:
        pending.add(parent)
    if not parent and not orders:
        errors.append("no broker order ID or matching order book rows")
    for oid in sorted(pending):
        try:
            if transport.cancel_order({"id": oid}).get("s") != "ok":
                errors.append(f"cancel rejected for {oid}")
        except Exception:
            errors.append(f"cancel unconfirmed for {oid}")

    # Positions can lag the order book. A position-specific exit closes only
    # existing exposure, including non-lot partial fills, without opening shorts.
    exposed = set()
    for row in orders.values():
        symbol = row.get("symbol")
        if not isinstance(symbol, str) or not symbol.strip() or not row.get("filledQty"):
            continue
        if symbol not in symbols:
            # A broker-reported wrong contract is only safe to close if it
            # belongs to this request and was flat before submission.
            if (
                row.get("orderTag") not in (tag, f"1:{tag}")
                or row.get("productType") != "INTRADAY"
                or before.get(symbol)
            ):
                errors.append(f"unexpected position requires review: {symbol}")
                continue
            symbols.add(symbol)
        if isinstance(intent, BasketIntent) and row.get("side") == 1:
            exposed.add(symbol)

    errors.extend(_flatten(transport, symbols, exposed, tag, parent))
    return tuple(errors)


def _flatten(
    transport: FyersTransport, symbols: set[str], exposed: set[str], tag: str = "", parent: str = ""
) -> tuple[str, ...]:
    """Exit only the affected intraday positions, including pre-submission mismatches."""
    errors = []
    attempted = set()
    for _ in range(2):
        try:
            net = _positions(transport)
            exposed.update(symbol for symbol in symbols if net.get(symbol))
        except Exception:
            errors.append("positions unavailable")
            exposed.update(symbols)
        # Re-read positions after cancellation to catch a late fill. Do not
        # submit a second counter order for an unconfirmed exit.
        for symbol in sorted(exposed - attempted):
            attempted.add(symbol)
            try:
                response = transport.exit_positions({"id": f"{symbol}-INTRADAY"})
                if response.get("s") != "ok" or response.get("code") == 201:
                    errors.append(f"exit unconfirmed for {symbol}")
            except Exception:
                errors.append(f"exit failed for {symbol}")
    try:
        final = _orders(transport, tag, parent) if tag else []
        if any(row.get("status") not in _TERMINAL for row in final):
            errors.append("orders still pending")
        net = _positions(transport)
        errors.extend(f"still exposed to {symbol}" for symbol in sorted(symbols) if net.get(symbol))
    except Exception:
        errors.append("recovery unverified")
    return tuple(errors)


class FyersExecutor(Session):
    """Single writer for both intraday symbols. Use a unique stream_id per submission.

    Paper uses the modeled limit as an immediate fill. Live requires a synchronous
    transport. On shutdown, account and basket state reflect the last complete
    settlement. Recovery orders require independent broker reconciliation.
    """

    def __init__(
        self,
        risk: RiskManager,
        state: DailySessionState,
        transport: FyersTransport | None = None,
    ) -> None:
        super().__init__(risk, state)
        if self.config.execution_mode is ExecutionMode.PAPER:
            self.transport = None
        elif self.config.execution_mode is ExecutionMode.LIVE and transport is not None:
            self.transport = transport
        else:
            raise ValueError("Expected paper mode or live mode with a transport")
        self._stopped = False

    def execute(
        self,
        intent: Intent,
        *,
        ce_price: Decimal,
        pe_price: Decimal,
        stream_id: str,
    ) -> ExecutionResult:
        """Use unslipped quotes. A risk rejection occurs before any order submission."""
        if self._stopped:
            return ExecutionResult(rejection="session_shutdown", shutdown_required=True)
        if isinstance(intent, BasketIntent):
            check = self.risk.check_entry(self.state, intent, ce_price=ce_price, pe_price=pe_price)
            if not check.allowed:
                return ExecutionResult(rejection=check.rejection)
            source = intent
        else:
            source = self._position(intent)
        quote = modeled_fill(
            self.config,
            intent,
            (source.ce_contract, source.pe_contract),
            (ce_price, pe_price),
            intent.decision_time,
            stream_id,
        )
        payload = _payload(quote)
        if self.transport is not None:
            return self._live(intent, quote, payload)
        return self._settle(intent, quote)

    def _settle(self, intent: Intent, fill: BasketFill) -> ExecutionResult:
        if isinstance(intent, BasketIntent):
            self._open(intent, fill)
            return ExecutionResult(fill=fill)
        return ExecutionResult(fill=fill, closed=self._close(intent, fill))

    def _live(self, intent: Intent, quote: BasketFill, payload: Payload) -> ExecutionResult:
        transport = self.transport
        assert transport is not None
        tag = payload["orderTag"]
        parent = ""
        rows = []
        submitted = False
        net = {}
        v2_exit = isinstance(self.config, StrategyV2Config) and not isinstance(intent, BasketIntent)
        symbols = {intent.ce_contract_id, intent.pe_contract_id}
        try:
            # The exchange stream group is separate from our per-order stream_id.
            group = transport.stream_key(intent.ce_contract_id)
            if not group.strip() or group != transport.stream_key(intent.pe_contract_id):
                raise _Mismatch("Mismatched FYERS stream groups")
            # Do not add to unrelated holdings or sell to open on stale local state.
            net = _positions(transport)
            expected = (
                0 if isinstance(intent, BasketIntent) else self._position(intent).quantity_per_leg
            )
            if any(
                net.get(s, 0) != expected for s in (intent.ce_contract_id, intent.pe_contract_id)
            ):
                raise _Mismatch("Unexpected intraday position")
            submitted = True
            ack = transport.place_multileg_order(payload)
            if isinstance(ack.get("id"), str):
                parent = ack["id"].strip()
            if ack.get("s") != "ok" or not parent:
                raise _Mismatch("Rejected or unacknowledged order")
            # A placement acknowledgement is never evidence of a fill. Allow
            # bounded order-book propagation, without resubmitting the order.
            for attempt in range(3):
                if attempt:
                    sleep(0.1)
                rows = _orders(transport, tag, parent)
                if any(row.get("status") in (1, 5) for row in rows) or (
                    len(rows) >= 2 and all(row.get("status") == 2 for row in rows)
                ):
                    break
            fill = _reconcile(self.config, quote, rows, tag, parent)
            if v2_exit:
                remaining = expected - intent.quantity_per_leg
                after = _positions(transport)
                if any(after.get(symbol, 0) != remaining for symbol in symbols):
                    raise _Mismatch("Unexpected residual intraday position")
        except _Mismatch as exc:
            note = str(exc)
        except Exception as exc:
            note = f"FYERS reconciliation failed ({type(exc).__name__})"
        else:
            if self.risk.check_reconciliation(self.state, intent, fill) is None:
                return self._settle(intent, fill)
            note = "Fill does not match the session or intent"

        self._stopped = True
        failure = BasketFill(
            basket_id(intent), quote.stream_id, intent.side, None, None, False, note
        )
        self.risk.check_reconciliation(self.state, intent, failure)
        if submitted:
            errors = _recover(transport, intent, tag, parent, rows, net)
        elif v2_exit:
            errors = _flatten(transport, symbols, set())
        else:
            errors = (note,)
        return ExecutionResult(
            fill=failure,
            rejection=note,
            shutdown_required=True,
            recovery_errors=errors,
        )
