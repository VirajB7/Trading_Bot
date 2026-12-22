from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D

import pytest

from models import (
    AccountState,
    BasketNumber,
    DailySessionState,
    ExitReason,
    OrderSide,
    RiskMode,
    ShutdownReason,
)
from risk import RiskManager
from strategy.exits import evaluate_exit
from tests.risk.helpers import CONFIG, DAY, FIRST, MINUTE, QUOTE, SECOND, intent, position

B2 = BasketNumber.SECOND
NEXT_DAY = timedelta(days=1)


@pytest.fixture
def manager():
    return RiskManager(CONFIG, AccountState.initialize(CONFIG.starting_capital_inr))


def check(manager, state, order, price=QUOTE):
    return manager.check_entry(state, order, ce_price=price, pe_price=price)


def after_first(realized, *, target=False):
    return DailySessionState(
        DAY,
        baskets_entered=1,
        last_exit_time=SECOND - 15 * MINUTE,
        realized_pnl_inr=D(realized),
        daily_target_hit=target,
    )


def enter(manager, state, number=BasketNumber.FIRST):
    order = intent(number)
    decision = check(manager, state, order)
    assert decision.allowed
    state.open_basket = position(number)
    state.baskets_entered += 1
    assert decision.required_cash_inr == state.open_basket.entry_cash_outflow_inr
    manager.account.available_cash_inr -= decision.required_cash_inr


def settle(manager, state, net, when):
    manager.account.available_cash_inr += state.open_basket.entry_cash_outflow_inr + net
    state.open_basket = None
    state.realized_pnl_inr += net
    state.last_exit_time = when
    return manager.monitor(state, as_of=when)


@pytest.mark.parametrize("mode", list(RiskMode))
def test_cash_includes_both_charged_legs_but_slippage_only_once(manager, mode):
    manager = RiskManager(replace(CONFIG, risk_mode=mode), manager.account)
    state, order = DailySessionState(DAY), intent()
    gross = D(15000)
    taxable = D(40) + gross * D("0.0003563")
    required = gross + taxable * D("1.18") + gross * D("0.00003")
    manager.account.available_cash_inr = required - D("0.01")
    rejected = check(manager, state, order)
    assert rejected.rejection == "insufficient_cash"
    assert rejected.required_cash_inr == required
    assert (order.lots, order.quantity_per_leg) == (2, 150)
    assert state == DailySessionState(DAY)
    manager.account.available_cash_inr = required
    decision = check(manager, state, order)
    assert decision.allowed
    assert manager.account.available_cash_inr == required
    assert (decision.planned_risk_inr, decision.planned_target_inr) == (1500, 3000)


@pytest.mark.parametrize(
    "target,realized,allowed",
    [
        (False, "-750", True),
        (False, "-750.01", False),
        (True, "2250", True),
        (True, "2249.99", False),
    ],
)
@pytest.mark.parametrize("mode", list(RiskMode))
def test_full_second_risk_must_fit_remaining_budget(manager, target, realized, allowed, mode):
    manager = RiskManager(replace(CONFIG, risk_mode=mode), manager.account)
    state = after_first(realized, target=target)
    order = intent(B2)
    result = check(manager, state, order)
    assert result.allowed is allowed
    assert (result.planned_risk_inr, result.planned_target_inr) == (750, 1500)
    if not allowed:
        assert result.rejection == "insufficient_risk_budget"
    assert (order.lots, order.quantity_per_leg) == (1, 75)
    assert not state.session_locked


def test_percentage_mode_reprices_instead_of_trusting_signal_or_tightening_stop(manager):
    manager = RiskManager(replace(CONFIG, risk_mode=RiskMode.PREMIUM_PCT), manager.account)
    order = replace(intent(), planned_risk_inr=D(50), planned_target_inr=D(100))
    result = check(manager, DailySessionState(DAY), order, D(50))
    assert result.rejection == "insufficient_risk_budget"
    assert result.planned_risk_inr == D("1504.5")
    assert result.planned_target_inr == D(3009)
    assert (order.lots, order.quantity_per_leg, order.planned_risk_inr) == (2, 150, 50)
    assert check(manager, DailySessionState(DAY), order, QUOTE).allowed
    stressed = RiskManager(replace(manager.config, slippage_multiplier=D(2)), manager.account)
    assert not check(stressed, DailySessionState(DAY), order, QUOTE).allowed


def test_post_target_percentage_reentry_respects_cash_and_full_stop_to_the_tick(manager):
    manager = RiskManager(replace(CONFIG, risk_mode=RiskMode.PREMIUM_PCT), manager.account)
    state = after_first(2250, target=True)
    order = replace(intent(B2), planned_risk_inr=D(750), planned_target_inr=D(1500))
    quotes = {"ce_price": D("59.85"), "pe_price": D("39.90")}
    exact = manager.check_entry(state, order, **quotes)
    assert exact.allowed and exact.planned_risk_inr == state.remaining_risk_budget(CONFIG) == 750

    # A single tick on just the put pushes the repriced stop over the protected budget.
    higher = manager.check_entry(state, order, ce_price=quotes["ce_price"], pe_price=D("39.95"))
    assert higher.rejection == "insufficient_risk_budget"
    assert (higher.planned_risk_inr, higher.planned_target_inr) == (D("750.375"), D("1500.75"))
    cash = exact.required_cash_inr - D("0.01")
    manager.account.available_cash_inr = cash
    short = manager.check_entry(state, order, **quotes)
    assert short.rejection == "insufficient_cash"
    assert short.required_cash_inr == exact.required_cash_inr
    assert manager.account.available_cash_inr == cash and state == after_first(2250, target=True)
    assert (order.lots, order.quantity_per_leg, order.planned_risk_inr) == (1, 75, 750)


def test_sequence_cooldown_and_day_boundaries(manager):
    state = DailySessionState(DAY)
    assert not check(manager, state, intent(B2)).allowed
    assert not check(manager, state, replace(intent(), lots=1, quantity_per_leg=75)).allowed
    enter(manager, state)
    assert not check(manager, state, intent(B2)).allowed
    state = after_first(0)
    assert not check(manager, state, intent()).allowed
    for wrong in (SECOND - MINUTE, SECOND.replace(hour=14), SECOND + NEXT_DAY):
        assert not check(manager, state, replace(intent(B2), decision_time=wrong)).allowed
    assert check(manager, state, intent(B2)).allowed
    assert not check(manager, replace(state, baskets_entered=2), intent(B2)).allowed
    one = RiskManager(replace(CONFIG, max_baskets_per_day=1), manager.account)
    assert not check(one, state, intent(B2)).allowed


@pytest.mark.parametrize("loss", ["-1500", "-1500.01", "-2200"])
def test_loss_locks_even_if_actual_exit_recovers(manager, loss):
    state = DailySessionState(DAY)
    enter(manager, state)
    assert manager.monitor(state, as_of=FIRST + 2 * MINUTE, open_net_pnl_inr=D("-1499.99")) is None
    reason = manager.monitor(state, as_of=FIRST + 3 * MINUTE, open_net_pnl_inr=D(loss))
    assert reason is ExitReason.DAILY_LOSS_LIMIT
    assert state.session_locked and state.lock_reason is ShutdownReason.DAILY_LOSS_LIMIT
    assert state.open_basket is not None
    settle(manager, state, D(-200), FIRST + 4 * MINUTE)
    assert not check(manager, state, intent(B2)).allowed
    assert not manager.account.account_shutdown
    fresh = DailySessionState(DAY + NEXT_DAY)
    assert check(manager, fresh, replace(intent(), decision_time=FIRST + NEXT_DAY)).allowed


def test_realized_plus_open_hits_loss_before_second_basket_exit(manager):
    state = after_first(-750)
    manager.account.available_cash_inr -= 750
    enter(manager, state, B2)
    assert manager.monitor(state, as_of=SECOND + 2 * MINUTE, open_net_pnl_inr=D(-750)) is (
        ExitReason.DAILY_LOSS_LIMIT
    )
    assert manager.account.equity_inr == 98500


@pytest.mark.parametrize(
    "net,reason", [(-750, ExitReason.BASKET_STOP_LOSS), (1500, ExitReason.BASKET_TAKE_PROFIT)]
)
def test_consumed_target_allows_second_basket_own_exit(manager, net, reason):
    state = DailySessionState(DAY)
    enter(manager, state)
    assert manager.monitor(state, as_of=FIRST + 2 * MINUTE, open_net_pnl_inr=D("2999.99")) is None
    trigger = manager.monitor(state, as_of=FIRST + 3 * MINUTE, open_net_pnl_inr=D(3000))
    assert trigger is ExitReason.DAILY_PROFIT_TARGET
    assert state.daily_target_hit and not state.session_locked
    assert settle(manager, state, D(3000), FIRST + 4 * MINUTE) is None
    enter(manager, state, B2)
    for minute, pnl in enumerate((0, 100, -100, 500, net), start=2):
        now = SECOND + minute * MINUTE
        assert manager.monitor(state, as_of=now, open_net_pnl_inr=D(pnl)) is None
        assert manager.account.equity_inr == 103000 + pnl
        exit_order = evaluate_exit(state.open_basket, CONFIG, as_of=now, net_pnl_inr=D(pnl))
        if pnl != net:
            assert exit_order is None
    assert exit_order.reason is reason
    settle(manager, state, D(net), now + MINUTE)
    assert state.realized_pnl_inr == 3000 + net
    assert not check(manager, state, intent(B2)).allowed


def test_flat_target_crossing_and_configurable_reentry(manager):
    state = after_first(3000)
    assert check(manager, state, intent(B2)).allowed
    assert state.daily_target_hit
    disabled = RiskManager(replace(CONFIG, allow_second_after_target=False), manager.account)
    assert not check(disabled, state, intent(B2)).allowed


@pytest.mark.parametrize("mark", [-1500, -1700])
def test_profit_floor_after_target_including_gap(manager, mark):
    state = after_first(3000, target=True)
    manager.account.available_cash_inr += 3000
    enter(manager, state, B2)
    assert manager.monitor(state, as_of=SECOND + 2 * MINUTE, open_net_pnl_inr=D("-1499.99")) is None
    assert manager.monitor(state, as_of=SECOND + 3 * MINUTE, open_net_pnl_inr=D(mark)) is (
        ExitReason.POST_TARGET_PROFIT_FLOOR
    )
    assert state.session_locked and state.lock_reason is ShutdownReason.POST_TARGET_PROFIT_FLOOR
    settle(manager, state, D(-1000), SECOND + 4 * MINUTE)
    assert state.remaining_risk_budget(CONFIG) == 0


def test_first_exit_floor_equality_is_deferred_only_until_settlement(manager):
    state = DailySessionState(DAY)
    enter(manager, state)
    target = FIRST + 2 * MINUTE
    assert manager.monitor(state, as_of=target, open_net_pnl_inr=D(3000)) is (
        ExitReason.DAILY_PROFIT_TARGET
    )
    when = target + MINUTE
    assert manager.monitor(state, as_of=when, open_net_pnl_inr=D(1500), exit_pending=True) is None
    assert manager.account.equity_inr == 101500 and not state.session_locked
    assert settle(manager, state, D(1500), when) is ExitReason.POST_TARGET_PROFIT_FLOOR
    assert state.session_locked and state.remaining_risk_budget(CONFIG) == 0


def test_floor_applies_to_actual_fill_below_target_before_reentry(manager):
    state = DailySessionState(DAY)
    enter(manager, state)
    manager.monitor(state, as_of=FIRST + 2 * MINUTE, open_net_pnl_inr=D(3050))
    assert (
        settle(manager, state, D(1499), FIRST + 3 * MINUTE) is ExitReason.POST_TARGET_PROFIT_FLOOR
    )
    assert not check(manager, state, intent(B2)).allowed


def test_drawdown_from_open_peak_persists_across_days_and_restart(tmp_path):
    path = tmp_path / "account.json"
    manager = RiskManager(CONFIG, AccountState.initialize(D(100000)), checkpoint_path=path)
    state = DailySessionState(DAY)
    enter(manager, state)
    peak = FIRST + 2 * MINUTE
    assert manager.monitor(state, as_of=peak, open_net_pnl_inr=D(2000)) is None
    assert manager.account.high_water_mark_inr == 102000
    # Recreate the manager and restore the peak, with the settled entry debit still in cash.
    account = AccountState.initialize(D(100000))
    account.available_cash_inr = manager.account.available_cash_inr
    manager = RiskManager(CONFIG, account, checkpoint_path=path)
    assert account.high_water_mark_inr == 102000
    manager.monitor(state, as_of=peak + MINUTE, open_net_pnl_inr=D("-23499.99"))
    assert not account.account_shutdown
    breach = peak + 2 * MINUTE
    assert (
        manager.monitor(state, as_of=breach, open_net_pnl_inr=D(-23500))
        is ExitReason.ACCOUNT_DRAWDOWN
    )
    assert account.drawdown_pct == D("0.25")
    assert account.shutdown_reason is ShutdownReason.ACCOUNT_DRAWDOWN
    assert state.lock_reason is ShutdownReason.DAILY_LOSS_LIMIT
    with pytest.raises(ValueError, match="Flatten"):
        manager.operator_reset(state)
    settle(manager, state, D(-23600), breach + MINUTE)
    assert account.shutdown_at == breach
    tomorrow = DailySessionState(DAY + NEXT_DAY)
    order = replace(intent(), decision_time=FIRST + NEXT_DAY)
    assert check(manager, tomorrow, order).rejection == "account_shutdown"
    recovered = AccountState.initialize(D(105000))
    restarted = RiskManager(CONFIG, recovered, checkpoint_path=path)
    assert check(restarted, tomorrow, order).rejection == "account_shutdown"
    assert recovered.shutdown_at == breach
    restarted.operator_reset(tomorrow)
    assert not recovered.account_shutdown and recovered.shutdown_at is None
    assert recovered.shutdown_reason is None and recovered.high_water_mark_inr == 105000
    assert check(restarted, tomorrow, order).allowed
    reloaded = RiskManager(CONFIG, AccountState.initialize(D(105000)), checkpoint_path=path)
    assert not reloaded.account.account_shutdown


def test_drawdown_independent_of_daily_stop_and_reset_rebases_peak(manager):
    account = manager.account
    account.high_water_mark_inr = D(133000)
    state = DailySessionState(DAY)
    enter(manager, state)
    assert manager.monitor(state, as_of=FIRST + 2 * MINUTE, open_net_pnl_inr=D(-250)) is (
        ExitReason.ACCOUNT_DRAWDOWN
    )
    assert not state.session_locked
    settle(manager, state, D(-300), FIRST + 3 * MINUTE)
    assert account.account_shutdown
    manager.operator_reset(state)
    assert account.high_water_mark_inr == D(99700)
    assert manager.monitor(state, as_of=FIRST + 4 * MINUTE) is None
    with pytest.raises(ValueError, match="No drawdown"):
        manager.operator_reset(state)


def test_corrupt_checkpoint_is_not_silently_replaced(tmp_path):
    path = tmp_path / "risk.json"
    path.write_text("broken")
    with pytest.raises(ValueError):
        RiskManager(CONFIG, AccountState.initialize(D(100000)), checkpoint_path=path)
    assert path.read_text() == "broken"


def test_missing_mark_and_wrong_timestamps_leave_account_unchanged(manager):
    state = DailySessionState(DAY)
    enter(manager, state)
    before = replace(manager.account)
    with pytest.raises(TypeError):
        manager.monitor(state, as_of=FIRST + 2 * MINUTE)
    for wrong in (FIRST, FIRST + NEXT_DAY, FIRST.replace(tzinfo=None)):
        with pytest.raises(ValueError):
            manager.monitor(state, as_of=wrong, open_net_pnl_inr=D(9999))
    assert manager.account == before


@pytest.mark.parametrize(
    "missing_ce,missing_pe", [(True, False), (False, True), (True, True), (False, False)]
)
def test_failed_reconciliation_requests_flatten_and_locks_session(manager, missing_ce, missing_pe):
    state = DailySessionState(DAY)
    fill = position().entry_fill
    assert manager.check_reconciliation(state, intent(), fill) is None
    partial = replace(
        fill,
        is_complete=False,
        ce_fill=None if missing_ce else fill.ce_fill,
        pe_fill=None if missing_pe else fill.pe_fill,
    )
    assert (
        manager.check_reconciliation(state, intent(), partial)
        is ExitReason.INCOMPLETE_FILL_SHUTDOWN
    )
    assert state.lock_reason is ShutdownReason.INCOMPLETE_FILL_RECONCILIATION
    assert check(manager, state, intent()).rejection == "session_locked"
    assert not manager.account.account_shutdown


def test_complete_but_mismatched_fill_locks_session(manager):
    fill = position().entry_fill
    wrong_ce = replace(fill.ce_fill, contract=replace(fill.ce_fill.contract, contract_id="other"))
    for wrong in (replace(fill, ce_fill=wrong_ce), position(B2).entry_fill):
        state = DailySessionState(DAY)
        assert (
            manager.check_reconciliation(state, intent(), wrong)
            is ExitReason.INCOMPLETE_FILL_SHUTDOWN
        )
        assert state.session_locked


def test_incomplete_or_wrong_basket_exit_locks_session(manager):
    state = DailySessionState(DAY)
    enter(manager, state)
    pos = state.open_basket
    expected = evaluate_exit(pos, CONFIG, as_of=FIRST + 2 * MINUTE, net_pnl_inr=D(3000))
    buy = pos.entry_fill
    sell = replace(
        buy,
        side=OrderSide.SELL,
        ce_fill=replace(buy.ce_fill, side=OrderSide.SELL, fill_time=FIRST + 3 * MINUTE),
        pe_fill=replace(buy.pe_fill, side=OrderSide.SELL, fill_time=FIRST + 3 * MINUTE),
    )
    assert manager.check_reconciliation(state, expected, sell) is None
    for bad in (replace(sell, basket_id="other"), replace(sell, is_complete=False, ce_fill=None)):
        current = replace(state)
        assert (
            manager.check_reconciliation(current, expected, bad)
            is ExitReason.INCOMPLETE_FILL_SHUTDOWN
        )
        assert current.session_locked and current.open_basket == pos


def test_failed_durable_reset_keeps_trading_disabled(tmp_path, monkeypatch):
    path = tmp_path / "account.json"
    account = AccountState.initialize(D(100000))
    manager = RiskManager(CONFIG, account, checkpoint_path=path)
    account.available_cash_inr = D(75000)
    state = DailySessionState(DAY)
    assert manager.monitor(state, as_of=FIRST) is ExitReason.ACCOUNT_DRAWDOWN
    before = path.read_bytes()

    def fail_write(*args):
        raise OSError("checkpoint unavailable")

    monkeypatch.setattr(type(path), "replace", fail_write)
    with pytest.raises(OSError, match="checkpoint"):
        manager.operator_reset(state)
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]
    assert account.account_shutdown and account.high_water_mark_inr == 100000
    assert check(manager, state, intent()).rejection == "account_shutdown"


def test_reject_out_of_window_intent_and_stale_leg(manager):
    state = DailySessionState(DAY)
    late = replace(intent(), decision_time=SECOND + MINUTE)
    assert check(manager, state, late).rejection == "entry_timing"
    fill = position().entry_fill
    stale = replace(fill, pe_fill=replace(fill.pe_fill, fill_time=FIRST - MINUTE))
    assert (
        manager.check_reconciliation(state, intent(), stale) is ExitReason.INCOMPLETE_FILL_SHUTDOWN
    )
    assert state.session_locked
