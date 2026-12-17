"""Fake FYERS responses only. No authentication, credentials or network."""

import json
from dataclasses import replace
from decimal import Decimal as D
from unittest.mock import Mock

import pytest

from execution import FyersExecutor, FyersSDKTransport
from models import (
    AccountState,
    DailySessionState,
    ExecutionMode,
    ExitIntent,
    ExitReason,
    ShutdownReason,
)
from risk import RiskManager
from tests.risk.helpers import CONFIG, DAY, FIRST, MINUTE, intent

CE, PE = "NIFTY-CE", "NIFTY-PE"
STREAM = "straddle/entry:2025-03-25 10:00:00 +05:30"
PRICES = {"ce_price": D("49.86"), "pe_price": D("10.01")}
EXIT = ExitIntent("intent-1", ExitReason.BASKET_STOP_LOSS, FIRST + MINUTE, CE, PE, 2, 150)


class Broker:
    """Native SDK-shaped order book with an unrelated open order and position."""

    def __init__(self):
        self.calls = []
        self.net = {"UNRELATED": 25}
        self.orders = [{"id": "other", "orderTag": "1:other", "status": 6}]
        self.changes = {}
        self.fail_cancel = False
        self.fail_exit = False
        self.reject = False
        self.timeout = False
        self.delay = False

    def stream_key(self, symbol):
        return "S1"

    def positions(self):
        return {
            "s": "ok",
            "netPositions": [
                {"symbol": symbol, "productType": "INTRADAY", "netQty": qty}
                for symbol, qty in self.net.items()
            ],
        }

    def place_multileg_order(self, data):
        self.calls.append(("place", data))
        if self.reject:
            return {"s": "error", "code": -50}
        parent = f"order-{len(self.calls)}"
        for name, leg in data["legs"].items():
            row = {
                **leg,
                "id": f"{parent}-{name}",
                "exchOrdId": f"exchange-{parent}",
                "parentId": parent,
                "status": 2,
                "orderTag": "1:" + data["orderTag"],
                "productType": "INTRADAY",
                "filledQty": leg["qty"],
                "remainingQuantity": 0,
                "tradedPrice": "49.95" if name == "leg1" else "10.05",
                "orderDateTime": "25-Mar-2025 10:00:03"
                if leg["side"] == 1
                else "25-Mar-2025 10:01:02",
                **self.changes.get(name, {}),
            }
            self.orders.append(row)
            symbol = row["symbol"]
            self.net[symbol] = self.net.get(symbol, 0) + row["side"] * row["filledQty"]
        if self.timeout:
            raise TimeoutError
        return {"s": "ok", "id": parent}

    def orderbook(self):
        if self.delay:
            self.delay = False
            return {"s": "ok", "orderBook": []}
        return {"s": "ok", "orderBook": list(reversed(self.orders))}

    def cancel_order(self, data):
        self.calls.append(("cancel", data["id"]))
        if self.fail_cancel:
            raise TimeoutError
        for row in self.orders:
            if row["id"] == data["id"]:
                row["status"] = 1
        return {"s": "ok"}

    def exit_positions(self, data):
        self.calls.append(("flatten", data["id"]))
        if self.fail_exit and data["id"] == CE + "-INTRADAY":
            return {"s": "error"}
        self.net[data["id"].removesuffix("-INTRADAY")] = 0
        return {"s": "ok", "code": 200}


def executor(transport, mode=ExecutionMode.LIVE, capital=D(100000)):
    risk = RiskManager(replace(CONFIG, execution_mode=mode), AccountState.initialize(capital))
    return FyersExecutor(risk, DailySessionState(DAY), transport)


def enter(broker):
    return broker.execute(intent(), **PRICES, stream_id=STREAM)


def test_live_native_payload_and_real_fills_both_directions():
    transport = Broker()
    transport.delay = True
    broker = executor(transport)
    result = enter(broker)
    assert not result.shutdown_required and result.fill.is_complete
    assert result.fill.ce_fill.stream_id == result.fill.pe_fill.stream_id == STREAM
    assert result.fill.ce_fill.fill_price == D("49.95")
    assert result.fill.ce_fill.slippage_per_unit == D("0.09")
    assert result.fill.fill_time == FIRST.replace(second=3)
    assert broker.state.open_basket.entry_fill == result.fill
    assert len(transport.calls) == 1
    payload = transport.calls[0][1]
    tag = payload["orderTag"]
    assert tag.isascii() and tag.isalnum() and len(tag) <= 16
    assert payload == {
        "orderTag": tag,
        "orderType": "2L",
        "productType": "INTRADAY",
        "validity": "IOC",
        "offlineOrder": False,
        "legs": {
            "leg1": {"symbol": CE, "qty": 150, "side": 1, "type": 1, "limitPrice": D("50")},
            "leg2": {"symbol": PE, "qty": 150, "side": 1, "type": 1, "limitPrice": D("10.10")},
        },
    }
    close = broker.execute(EXIT, **PRICES, stream_id="close")
    sell = transport.calls[1][1]
    assert sell["orderTag"] != tag
    assert [leg["side"] for leg in sell["legs"].values()] == [-1, -1]
    assert sell["legs"]["leg1"]["limitPrice"] == D("49.70")
    assert sell["legs"]["leg2"]["limitPrice"] == D("9.95")
    assert close.closed.data_valid and close.closed.gross_execution_pnl_inr == 0
    assert close.closed.exit_fill == close.fill
    assert broker.state.open_basket is None
    assert transport.net == {"UNRELATED": 25, CE: 0, PE: 0}


def test_paper_round_trip_never_touches_transport():
    transport = Mock()
    broker = executor(transport, ExecutionMode.PAPER)
    result = enter(broker)
    assert result.fill.is_complete and result.fill.fill_time == FIRST
    assert result.fill.ce_fill.fill_price == D("50")
    assert result.fill.pe_fill.fill_price == D("10.10")
    close = broker.execute(EXIT, **PRICES, stream_id="close")
    assert close.fill.is_complete and close.closed.data_valid
    assert close.closed.gross_execution_pnl_inr == -D("0.45") * 150
    assert transport.mock_calls == []


def test_partial_buy_cancel_then_flatten_and_lock(monkeypatch):
    monkeypatch.setattr("execution.fyers.sleep", lambda _: None)
    transport = Broker()
    transport.changes = {"leg2": {"status": 6, "filledQty": 75, "remainingQuantity": 75}}
    broker = executor(transport)
    result = enter(broker)
    assert result.shutdown_required and not result.fill.is_complete
    assert not result.recovery_errors
    assert transport.calls[1:] == [
        ("cancel", "order-1-leg2"),
        ("flatten", CE + "-INTRADAY"),
        ("flatten", PE + "-INTRADAY"),
    ]
    assert transport.net == {"UNRELATED": 25, CE: 0, PE: 0}
    assert broker.state.session_locked and broker.state.open_basket is None
    assert broker.state.lock_reason is ShutdownReason.INCOMPLETE_FILL_RECONCILIATION
    assert enter(broker).shutdown_required and len(transport.calls) == 4


@pytest.mark.parametrize(
    "change",
    [
        {"orderTag": "1:otherStream"},
        {"stream_id": "wrong"},
        {"streamId": "wrong"},
        {"parentId": "different"},
        {"id": "order-1-leg1"},
        {"orderValidity": "DAY"},
        {"type": 2},
        {"side": -1},
        {"qty": 75},
        {"filledQty": 75},
        {"remainingQuantity": 75},
        {"status": 5, "filledQty": 0},
        {"exchOrdId": "different"},
        {"orderDateTime": "25-Mar-2025 09:59:59"},
        {"tradedPrice": "10.15"},
        {"tradedPrice": "NaN"},
        {"symbol": CE},
    ],
)
def test_mismatch_cannot_be_booked(change):
    transport = Broker()
    transport.changes = {"leg2": change}
    broker = executor(transport)
    result = enter(broker)
    assert result.shutdown_required and broker.state.session_locked
    assert not result.fill.is_complete and not broker.state.closed_baskets
    assert broker.risk.account.available_cash_inr == CONFIG.starting_capital_inr
    assert broker.state.baskets_entered == 0
    assert transport.net[CE] == transport.net.get(PE, 0) == 0
    assert transport.net["UNRELATED"] == 25
    assert ("flatten", CE + "-INTRADAY") in transport.calls


def test_rejected_submission_locks_even_when_no_leg_traded():
    transport = Broker()
    transport.reject = True
    broker = executor(transport)
    assert enter(broker).shutdown_required
    assert broker.state.session_locked
    assert len(transport.calls) == 1


def test_lost_ack_recovers_by_tag_without_double_submission():
    transport = Broker()
    transport.timeout = True
    result = enter(executor(transport))
    assert result.shutdown_required
    assert [action for action, _ in transport.calls] == ["place", "flatten", "flatten"]
    assert transport.net[CE] == transport.net[PE] == 0


def test_recovery_errors_do_not_suppress_other_leg_or_shutdown(monkeypatch):
    monkeypatch.setattr("execution.fyers.sleep", lambda _: None)
    transport = Broker()
    transport.fail_cancel = transport.fail_exit = True
    transport.changes = {"leg1": {"status": 6, "filledQty": 75}}
    result = enter(executor(transport))
    assert result.shutdown_required
    assert "orders still pending" in result.recovery_errors
    assert f"still exposed to {CE}" in result.recovery_errors
    assert transport.net[PE] == 0


def test_missing_child_report_with_partial_position_and_uncertain_flatten(monkeypatch):
    monkeypatch.setattr("execution.fyers.sleep", lambda _: None)
    transport = Broker()
    transport.changes = {"leg2": {"status": 6, "filledQty": 37, "remainingQuantity": 113}}
    # Only the CE appears in the order book. Positions reveal the partial PE.
    transport.orderbook = lambda: {
        "s": "ok",
        "orderBook": [row for row in transport.orders if row.get("symbol") != PE],
    }
    flatten = transport.exit_positions

    def lose_ack(data):
        response = flatten(data)
        if data["id"] == CE + "-INTRADAY":
            raise TimeoutError
        return response

    transport.exit_positions = lose_ack
    broker = executor(transport)
    result = enter(broker)
    assert result.shutdown_required and not result.fill.is_complete
    assert result.recovery_errors == (f"exit failed for {CE}",)
    assert broker.state.lock_reason is ShutdownReason.INCOMPLETE_FILL_RECONCILIATION
    assert broker.state.open_basket is None and broker.state.baskets_entered == 0
    assert enter(broker).rejection == "session_shutdown"
    assert transport.calls[1:] == [
        ("cancel", "order-1"),
        ("flatten", CE + "-INTRADAY"),
        ("flatten", PE + "-INTRADAY"),
    ]
    assert transport.net == {"UNRELATED": 25, CE: 0, PE: 0}


def test_partial_exit_failed_recovery_preserves_last_complete_settlement():
    transport = Broker()
    broker = executor(transport)
    assert enter(broker).fill.is_complete
    position = broker.state.open_basket
    cash = broker.risk.account.available_cash_inr
    transport.changes = {"leg1": {"status": 1, "filledQty": 75, "remainingQuantity": 75}}
    transport.fail_exit = True
    result = broker.execute(EXIT, **PRICES, stream_id="close")
    assert result.shutdown_required and result.closed is None
    assert result.recovery_errors == (f"exit unconfirmed for {CE}", f"still exposed to {CE}")
    assert broker.state.session_locked and broker.state.open_basket is position
    assert not broker.state.closed_baskets and broker.state.realized_pnl_inr == 0
    assert broker.risk.account.available_cash_inr == cash
    assert broker.execute(EXIT, **PRICES, stream_id="retry").rejection == "session_shutdown"
    assert transport.calls[2:] == [("flatten", CE + "-INTRADAY")]
    assert transport.net == {"UNRELATED": 25, CE: 75, PE: 0}


def test_failed_exit_closes_only_remaining_position_without_synthetic_settlement():
    transport = Broker()
    broker = executor(transport)
    enter(broker)
    transport.changes = {"leg1": {"status": 1, "filledQty": 0}}
    result = broker.execute(EXIT, **PRICES, stream_id="close")
    assert result.shutdown_required and result.closed is None
    assert transport.calls[2:] == [("flatten", CE + "-INTRADAY")]
    assert transport.net[CE] == transport.net[PE] == 0
    assert not broker.state.closed_baskets


def test_preflight_does_not_touch_existing_exposure_or_sell_to_open():
    transport = Broker()
    transport.net[CE] = 75
    broker = executor(transport)
    with pytest.raises(ValueError, match="open basket"):
        broker.execute(EXIT, **PRICES, stream_id="close")
    assert enter(broker).shutdown_required
    assert not transport.calls and transport.net[CE] == 75


def test_insufficient_cash_skips_without_shutdown_or_submission():
    transport = Mock()
    result = enter(executor(transport, capital=D(100)))
    assert not result.shutdown_required and result.rejection == "insufficient_cash"
    assert transport.mock_calls == []


def test_sdk_wrapper_uses_json_numbers_without_mutating_decimal_payload():
    client = Mock(is_async=False)
    client.place_multileg_order.return_value = {"s": "ok", "id": "1"}
    sdk = FyersSDKTransport(client, {CE: "S1", PE: "S1"})
    data = {"legs": {"leg1": {"limitPrice": D("45.05")}}}
    assert sdk.place_multileg_order(data)["id"] == "1"
    body = client.place_multileg_order.call_args.kwargs["data"]
    assert json.loads(json.dumps(body), parse_float=D) == data
    assert isinstance(data["legs"]["leg1"]["limitPrice"], D)
    with pytest.raises(ValueError, match="unscoped"):
        sdk.exit_positions({})
    client.exit_positions.assert_not_called()


def test_installed_sdk_accepts_native_multileg_signature_and_serializes_schema(tmp_path):
    # FYERS is an optional dependency. Exercise its real data= call and JSON
    # serialization with no credentials and a mock at the HTTP boundary.
    pytest.importorskip("fyers_apiv3")
    from fyers_apiv3.fyersModel import FyersModel

    transport = Broker()
    assert enter(executor(transport)).fill.is_complete
    payload = transport.calls[0][1]
    client = FyersModel(is_async=False, log_path=str(tmp_path))
    post = Mock()
    post.return_value.json.return_value = {"s": "ok", "id": "parent"}
    client.service.session.post = post
    sdk = FyersSDKTransport(client, {CE: "S1", PE: "S1"})
    assert sdk.place_multileg_order(payload) == {"s": "ok", "id": "parent"}
    post.assert_called_once()
    assert post.call_args.args[0].endswith("/multileg/orders/sync")
    body = json.loads(post.call_args.kwargs["data"], parse_float=D)
    assert body == payload
    assert body["orderType"] == "2L" and body["validity"] == "IOC"
    assert set(body["legs"]) == {"leg1", "leg2"}
    for leg in body["legs"].values():
        assert set(leg) == {"symbol", "qty", "side", "type", "limitPrice"}
        assert type(leg["qty"]) is int and leg["qty"] == 150
        assert isinstance(leg["limitPrice"], D)


def test_exchange_group_must_match_before_submission():
    transport = Broker()
    transport.stream_key = {CE: "S1", PE: "S2"}.__getitem__
    assert enter(executor(transport)).shutdown_required
    assert not transport.calls


def test_wrong_filled_symbol_is_closed_only_if_previously_flat():
    transport = Broker()
    transport.changes = {"leg2": {"symbol": "WRONG"}}
    result = enter(executor(transport))
    assert result.shutdown_required
    assert transport.net["WRONG"] == 0
    assert transport.net["UNRELATED"] == 25

    transport = Broker()
    transport.changes = {"leg2": {"symbol": "UNRELATED"}}
    result = enter(executor(transport))
    assert result.shutdown_required and result.recovery_errors
    assert ("flatten", "UNRELATED-INTRADAY") not in transport.calls


def test_late_position_after_cancellation_is_flattened_once(monkeypatch):
    monkeypatch.setattr("execution.fyers.sleep", lambda _: None)
    transport = Broker()
    transport.changes = {"leg2": {"status": 6, "filledQty": 0}}
    positions = transport.positions

    def delayed():
        if ("flatten", CE + "-INTRADAY") in transport.calls and len(transport.calls) == 3:
            transport.net[PE] = 75
        return positions()

    transport.positions = delayed
    result = enter(executor(transport))
    assert result.shutdown_required and not result.recovery_errors
    assert transport.calls[2:] == [("flatten", CE + "-INTRADAY"), ("flatten", PE + "-INTRADAY")]


def test_malformed_order_id_still_locks_and_flattens():
    transport = Broker()
    transport.changes = {"leg2": {"id": []}}
    result = enter(executor(transport))
    assert result.shutdown_required and result.recovery_errors
    assert transport.net[CE] == transport.net[PE] == 0


def test_ack_without_leg_reports_cancels_parent_and_checks_positions(monkeypatch):
    monkeypatch.setattr("execution.fyers.sleep", lambda _: None)
    transport = Broker()
    transport.orderbook = lambda: {"s": "ok", "orderBook": []}
    broker = executor(transport)
    result = enter(broker)
    assert result.shutdown_required and broker.state.open_basket is None
    assert transport.calls[1:] == [
        ("cancel", "order-1"),
        ("flatten", CE + "-INTRADAY"),
        ("flatten", PE + "-INTRADAY"),
    ]
    assert transport.net == {"UNRELATED": 25, CE: 0, PE: 0}


def test_no_live_fallback_without_transport():
    with pytest.raises(ValueError, match="transport"):
        executor(None)
