"""Synthetic M1 streams through real T4–T8 components, including the full warmup."""

import json
import re
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal as D

import pytest

from data.metadata import ContractRecord, TradingCalendar
from data.series import MINUTE
from data.storage import DataError
from engine import ReplayData, compare_risk_modes, run_replay, split_sessions
from engine.market import SPOT
from models import (
    IST,
    BasketNumber,
    Candle,
    ExitReason,
    OptionContract,
    OptionType,
    RiskMode,
    ShutdownReason,
    StrategyConfig,
    Timeframe,
)

DAYS = tuple(date(2025, 3, 3) + timedelta(days=i) for i in (0, 1, 2, 3, 4, 7, 8, 9, 10))
WARM = DAYS[:4]
DAY = DAYS[4]
CALENDAR = TradingCalendar(DAYS[0], DAYS[-1], DAYS, (DAYS[-1],), "synthetic")
CONFIG = StrategyConfig(D(100000))
RECORDS = tuple(
    ContractRecord(
        OptionContract(
            f"{strike}{right.value}", "NIFTY", DAYS[-1], D(strike), right, 75, D("0.05"), DAYS[0]
        ),
        None,
        "synthetic",
    )
    for strike in (25000, 25100)
    for right in OptionType
)


def at(hour, minute, day=DAY):
    return datetime.combine(day, time(hour, minute), IST)


def candle(symbol, when, price, close=None):
    price = D(price)
    close = D(close) if close is not None else price
    # Unrelated extremes would trigger false exits if marks used intrabar ranges.
    spread = 1 if symbol == SPOT else 20
    return Candle(
        symbol,
        Timeframe.M1,
        when,
        price,
        max(price, close) + spread,
        min(price, close) - spread,
        close,
    )


def spot(day):
    for minute in range(375):
        i = minute // 5
        if day in WARM:
            n = 75 * WARM.index(day) + i
            price = 24700 + n + 2 * (n % 2)
        else:
            price = [25002, 25003, 25004][i] if i < 3 else (25020 if i < 8 else 25100)
        yield candle(SPOT, at(9, 15, day) + minute * MINUTE, price)


@pytest.fixture
def rows():
    return {(day, SPOT): list(spot(day)) for day in DAYS}


def pair(rows, strike, start, prices):
    for right in OptionType:
        symbol = f"{strike}{right.value}"
        rows[start.date(), symbol] = [
            candle(symbol, start + i * MINUTE, *p)
            if isinstance(p, tuple)
            else candle(symbol, start + i * MINUTE, p)
            for i, p in enumerate(prices)
            if p is not None
        ]


def source(rows):
    return ReplayData(CALENDAR, RECORDS, lambda d, s: rows.get((d, s), ()))


def replay(rows, config=CONFIG, days=(DAY,)):
    return run_replay(source(rows), config, trade_sessions=days, warmup_sessions=WARM)


def test_chronological_split_and_strict_warmup(rows):
    train, test = split_sessions(DAYS[:8][::-1])
    assert train == DAYS[:6] and test == DAYS[6:8]
    assert split_sessions(DAYS).out_of_sample == DAYS[6:]
    with pytest.raises(ValueError):
        split_sessions([DAY, DAY])
    reads = []

    def load(day, symbol):
        assert day in train and (day not in WARM or symbol == SPOT)
        reads.append(day)
        return rows.get((day, symbol), ())

    data = ReplayData(CALENDAR, RECORDS, load)
    result = run_replay(data, CONFIG, trade_sessions=train[4:], warmup_sessions=WARM)
    assert result.trade_sessions == train[4:] and set(reads) == set(train)
    assert result.sessions[0].opening_range.frozen_at == at(9, 30)
    assert result.sessions[0].opening_range.high == 25005
    assert run_replay(data, CONFIG, trade_sessions=[DAY]).skipped == ()  # cold
    for wrong in ([DAY], [DAYS[5]], WARM[::-1], WARM * 2):
        with pytest.raises(ValueError, match="strictly"):
            run_replay(data, CONFIG, trade_sessions=[DAY], warmup_sessions=wrong)


def test_daily_stop_stays_latched_across_recovery_and_resets_next_session(rows):
    rows[DAYS[5], SPOT] = [candle(SPOT, b.timestamp, b.close + 100) for b in spot(DAYS[5])]
    for day, strike in ((DAY, 25000), (DAYS[5], 25100)):
        pair(rows, strike, at(9, 35, day), [90, (50, 44), 52, (51, 80)])
    pair(rows, 25100, at(10, 1), [50, 50, 50])
    result = replay(rows, days=(DAY, DAYS[5]))
    for state in result.sessions:
        assert state.lock_reason is ShutdownReason.DAILY_LOSS_LIMIT
        assert state.baskets_entered == 1 and state.open_basket is None
        (trade,) = state.closed_baskets
        assert trade.exit_reason is ExitReason.DAILY_LOSS_LIMIT
        assert trade.net_pnl_inr > 0
    trade = result.baskets[0]
    assert trade.position.entry_decision_time == at(9, 35)
    assert trade.position.entry_fill_time == at(9, 36)
    assert trade.position.entry_fill.ce_fill.reference_price == 50
    assert trade.exit_decision_time == at(9, 37)
    assert trade.exit_fill.fill_time == at(9, 38)
    assert trade.exit_fill.pe_fill.reference_price == 51
    assert result.metrics().max_drawdown_inr > 1500
    assert result.metrics().max_drawdown_pct > D("1.5")
    assert not result.account.account_shutdown


def test_target_reentry_new_atm_floor_and_report(rows, tmp_path):
    pair(rows, 25000, at(9, 36), [(50, 62), 62, 62])
    pair(rows, 25100, at(10, 1), [50, 38, 38, 38])
    result = replay(rows)
    (state,) = result.sessions
    first, second = result.baskets
    assert state.session_locked and state.daily_target_hit
    assert state.lock_reason is ShutdownReason.POST_TARGET_PROFIT_FLOOR
    assert first.exit_reason is ExitReason.DAILY_PROFIT_TARGET
    assert first.net_pnl_inr >= 3000
    assert first.position.ce_contract.strike == 25000 and first.position.lots == 2
    assert second.position.ce_contract.strike == 25100 and second.position.lots == 1
    assert (
        second.position.entry_decision_time == at(10, 0) >= first.exit_fill.fill_time + 15 * MINUTE
    )
    assert second.position.planned_risk_inr == 750 and second.position.planned_target_inr == 1500
    assert second.exit_reason is ExitReason.POST_TARGET_PROFIT_FLOOR
    first_mark = next(m for m in result.marks if m.number is BasketNumber.SECOND)
    assert first.net_pnl_inr + first_mark.pnl > 3000  # target already consumed
    assert second.exit_decision_time == at(10, 3)
    assert state.realized_pnl_inr < 1500
    metrics = result.metrics()
    assert metrics.trades == 2 and metrics.win_rate_pct == 50
    assert metrics.profit_factor == first.net_pnl_inr / -second.net_pnl_inr
    assert metrics.expectancy == state.realized_pnl_inr / 2
    assert metrics.profit_floor_breaches == 1
    assert result.metrics(BasketNumber.FIRST).net_pnl == first.net_pnl_inr
    assert result.metrics(BasketNumber.SECOND).net_pnl == second.net_pnl_inr
    assert result.account.available_cash_inr == 100000 + metrics.net_pnl
    path = tmp_path / "dashboard.json"
    result.export_json(path)
    report = json.loads(path.read_text())
    assert len(report["trades"]) == 2 and report["metrics"]["basket_2"]["trades"] == 1
    for key in ("expectancy", "max_drawdown_pct", "net_pnl", "win_rate_pct"):
        assert re.fullmatch(r"-?\d+(\.\d+)?", report[key])
    assert D(report["curve"][-1]["equity"]) == result.account.equity_inr
    assert max(D(p["drawdown_pct"]) for p in report["curve"]) == metrics.max_drawdown_pct


def test_first_target_in_transit_dip_does_not_block_guarded_reentry(rows):
    pair(rows, 25000, at(9, 36), [(50, 61), (61, 55), (59, 40)])
    pair(rows, 25100, at(10, 1), [50, 63, 63, 63])
    result = replay(rows)
    (state,) = result.sessions
    target, dip, fill = [m for m in result.marks if m.number is BasketNumber.FIRST]
    assert target.when == at(9, 37) and target.pnl >= 3000
    assert dip.when == fill.when == target.when + MINUTE
    assert not dip.settled and 0 < dip.pnl <= 1500
    assert fill.settled and 2250 <= fill.pnl < 3000
    assert state.daily_target_hit and not state.session_locked
    first, second = result.baskets
    assert first.exit_reason is ExitReason.DAILY_PROFIT_TARGET
    assert first.exit_decision_time == target.when and first.exit_fill.fill_time == fill.when
    assert first.exit_fill.ce_fill.reference_price == first.exit_fill.pe_fill.reference_price == 59
    assert second.position.entry_decision_time == at(10, 0)
    assert second.position.lots == 1 and second.position.planned_risk_inr == 750
    assert second.exit_reason is ExitReason.BASKET_TAKE_PROFIT
    assert result.metrics().profit_floor_breaches == 0


@pytest.mark.parametrize(
    "capital, dip, lock, shutdown",
    [
        (100000, 45, ShutdownReason.DAILY_LOSS_LIMIT, False),
        (30000, 54, None, True),
    ],
)
def test_first_exit_in_transit_still_monitors_loss_and_drawdown(rows, capital, dip, lock, shutdown):
    pair(rows, 25000, at(9, 36), [(50, 61), dip, 61])
    pair(rows, 25100, at(10, 1), [50, 63, 63, 63])
    config = replace(CONFIG, starting_capital_inr=D(capital), max_account_drawdown_pct=D("0.05"))
    result = replay(rows, config)
    (state,) = result.sessions
    (trade,) = result.baskets
    assert trade.exit_reason is ExitReason.DAILY_PROFIT_TARGET and trade.net_pnl_inr >= 3000
    assert state.lock_reason is lock
    assert result.account.account_shutdown is shutdown
    if shutdown:
        assert result.account.shutdown_at == at(9, 38)
        assert result.account.shutdown_reason is ShutdownReason.ACCOUNT_DRAWDOWN


def test_missing_leg_in_first_target_transit_invalidates_even_if_fill_exists(rows):
    pair(rows, 25000, at(9, 36), [(50, 61), 61, 61])
    rows[DAY, "25000CE"].pop(1)
    result = replay(rows)
    (trade,) = result.baskets
    assert trade.exit_reason is ExitReason.MISSING_DATA_INVALIDATION
    assert not trade.data_valid and trade.exit_fill is None
    assert result.sessions[0].daily_target_hit and result.sessions[0].session_locked
    assert result.account.available_cash_inr == CONFIG.starting_capital_inr
    assert result.metrics().profit_floor_breaches == 0


def test_first_target_settlement_below_floor_locks_and_counts_breach(rows):
    pair(rows, 25000, at(9, 36), [(50, 61), 61, 55])
    result = replay(rows)
    (trade,) = result.baskets
    assert trade.exit_reason is ExitReason.DAILY_PROFIT_TARGET
    assert 0 < trade.net_pnl_inr < 1500
    assert result.sessions[0].lock_reason is ShutdownReason.POST_TARGET_PROFIT_FLOOR
    assert result.metrics(BasketNumber.FIRST).profit_floor_breaches == 1


def test_second_exit_in_transit_still_latches_floor_despite_recovery(rows):
    pair(rows, 25000, at(9, 36), [(50, 62), 62, 62])
    pair(rows, 25100, at(10, 1), [50, 44, 36, 50])
    result = replay(rows)
    first, second = result.baskets
    assert second.exit_reason is ExitReason.BASKET_STOP_LOSS
    assert second.exit_decision_time == at(10, 3)
    stop, dip, fill = result.marks[-3:]
    assert first.net_pnl_inr + stop.pnl > 1500 >= first.net_pnl_inr + dip.pnl
    assert fill.settled and first.net_pnl_inr + fill.pnl > 1500
    assert result.sessions[0].lock_reason is ShutdownReason.POST_TARGET_PROFIT_FLOOR
    assert result.metrics().profit_floor_breaches == 0  # Only realized shortfalls count.


def test_target_gap_blocks_second_without_resizing(rows):
    pair(rows, 25000, at(9, 36), [(50, 61), 61, 58])
    pair(rows, 25100, at(10, 1), [50, 50, 50])
    result = replay(rows)
    (state,) = result.sessions
    assert state.daily_target_hit and 1500 < state.realized_pnl_inr < 2250
    assert state.baskets_entered == 1 and not state.session_locked
    (skip,) = result.skipped
    assert skip.reason == "insufficient_risk_budget" and skip.lots == 1


def test_drawdown_precedes_daily_loss_and_persists(rows):
    for day in (DAY, DAYS[5]):
        pair(rows, 25000, at(9, 36, day), [(50, 30), 50, 50])
    config = replace(CONFIG, max_account_drawdown_pct=D("0.05"))
    result = replay(rows, config, days=(DAY, DAYS[5]))
    (trade,) = result.baskets
    assert trade.exit_reason is ExitReason.ACCOUNT_DRAWDOWN
    assert result.account.shutdown_at == at(9, 37)
    assert result.account.account_shutdown and result.sessions[1].baskets_entered == 0
    assert result.metrics().max_drawdown_pct >= 5


@pytest.mark.parametrize("symbol", ["25000CE", "25000PE"])
@pytest.mark.parametrize("missing", [at(9, 34), at(9, 36)])
def test_one_missing_entry_leg_cannot_use_adjacent_quotes(rows, symbol, missing):
    pair(rows, 25000, at(9, 33), [40] * 6)
    rows[DAY, symbol] = [b for b in rows[DAY, symbol] if b.timestamp != missing]
    result = replay(rows, replace(CONFIG, risk_mode=RiskMode.PREMIUM_PCT))
    (skip,) = result.skipped
    assert skip.stage == ("signal" if missing == at(9, 34) else "fill")
    assert skip.reason == "missing_leg_data" and skip.lots == 2
    assert not result.baskets and result.sessions[0].baskets_entered == 0
    assert result.account.available_cash_inr == CONFIG.starting_capital_inr


@pytest.mark.parametrize("symbol", ["25000CE", "25000PE"])
@pytest.mark.parametrize("missing", [None, at(15, 13), at(15, 14), at(15, 15), at(10, 0)])
def test_eod_with_truncated_spot_and_missing_frozen_leg(rows, symbol, missing):
    rows[DAY, SPOT] = rows[DAY, SPOT][:20]
    pair(rows, 25000, at(9, 36), [50] * 339 + [(51, 36)])
    if missing:
        rows[DAY, symbol] = [b for b in rows[DAY, symbol] if b.timestamp != missing]
    result = replay(rows, replace(CONFIG, max_holding_minutes=400))
    (trade,) = result.baskets
    assert result.sessions[0].open_basket is None
    if missing:
        assert trade.exit_reason is ExitReason.MISSING_DATA_INVALIDATION
        assert not trade.data_valid and trade.exit_fill is None
        assert result.account.available_cash_inr == CONFIG.starting_capital_inr
        assert result.metrics().invalidated == 1 and result.metrics().trades == 0
        assert not result.report()["trades"]
    else:
        assert trade.exit_reason is ExitReason.EOD_SQUARE_OFF
        assert trade.exit_decision_time == at(15, 14)
        assert trade.exit_fill.fill_time == at(15, 15)
        assert trade.exit_fill.ce_fill.reference_price == 51
        assert trade.exit_fill.pe_fill.reference_price == 51
        assert trade.exit_fill.ce_fill.quantity == trade.exit_fill.pe_fill.quantity == 150


@pytest.mark.parametrize(
    ("capital", "signal", "fill", "stage", "reason"),
    [
        (15000, 40, 50, "fill", "insufficient_cash"),
        (100000, 40, 50, "fill", "insufficient_risk_budget"),
        (100000, 51, 40, "signal", "insufficient_risk_budget"),
        (100000, None, 40, "signal", "missing_leg_data"),
        (100000, 40, None, "fill", "missing_leg_data"),
    ],
)
def test_percentage_rejection_never_resizes(rows, capital, signal, fill, stage, reason):
    pair(rows, 25000, at(9, 34), [signal, 95, fill, 40])
    cfg = replace(CONFIG, risk_mode=RiskMode.PREMIUM_PCT, starting_capital_inr=D(capital))
    result = replay(rows, cfg)
    (skip,) = result.skipped
    assert (skip.stage, skip.reason, skip.lots) == (stage, reason, 2)
    assert result.metrics().skipped_by_reason == {reason: 1}
    assert not result.baskets and result.sessions[0].baskets_entered == 0
    assert result.account.available_cash_inr == capital


def test_modes_same_dates_different_thresholds_and_frozen_strike(rows):
    pair(rows, 25000, at(9, 34), [(95, 40), 95, (45, 45), 41, 41, 41] + [45] * 65)
    pair(rows, 25100, at(9, 36), [65] * 65)
    comparison = compare_risk_modes(
        source(rows), CONFIG, trade_sessions=[DAY], warmup_sessions=WARM
    )
    fixed, pct = comparison[RiskMode.FIXED_INR], comparison[RiskMode.PREMIUM_PCT]
    assert fixed.trade_sessions == pct.trade_sessions == (DAY,)
    assert fixed.account is not pct.account
    a, b = fixed.baskets[0], pct.baskets[0]
    assert a.position.entry_fill == b.position.entry_fill
    assert a.position.planned_risk_inr == 1500
    assert b.position.planned_risk_inr == b.position.entry_fill.total_gross_value * D(".10")
    assert a.exit_reason is ExitReason.MAX_HOLDING_TIME
    assert a.exit_decision_time == at(10, 36)
    assert a.exit_fill.ce_fill.contract.strike == 25000
    assert a.exit_fill.ce_fill.reference_price == 45
    assert b.exit_reason is ExitReason.BASKET_STOP_LOSS
    assert b.exit_decision_time == at(9, 38)
    audit = pct.report()["trades"][0]["entry_audit"]
    assert D(audit["signal_planned_risk"]) == D("40") * 2 * 150 * D(".10")
    assert D(audit["planned_risk"]) == b.position.planned_risk_inr
    assert audit["signal_planned_risk"] != audit["planned_risk"]
    assert all(check["passed"] for check in audit["checks"])


def test_gap_in_orb_and_conflicting_bars(rows):
    rows[DAY, SPOT].pop(1)
    result = replay(rows)
    assert result.sessions[0].opening_range is None and not result.skipped
    assert result.incomplete_spot_groups == (at(9, 15),)
    rows[DAY, SPOT].append(candle(SPOT, at(9, 15), 500))
    with pytest.raises(DataError, match="Conflicting"):
        replay(rows)


def test_reentry_uses_own_target_and_cost_stress_reprices_fills(rows):
    pair(rows, 25000, at(9, 36), [(50, 62), 62, 62])
    pair(rows, 25100, at(10, 1), [50, 63, 63, 63])
    baseline = replay(rows)
    stress = replay(rows, replace(CONFIG, slippage_multiplier=D(2)))
    for run in (baseline, stress):
        first, second = run.baskets
        assert first.exit_reason is ExitReason.DAILY_PROFIT_TARGET
        assert second.exit_reason is ExitReason.BASKET_TAKE_PROFIT
        assert second.net_pnl_inr >= 1500 and run.metrics().profit_floor_breaches == 0
        assert run.metrics().profit_factor is None
        assert run.metrics().win_rate_pct == 100
    assert stress.metrics().net_pnl < baseline.metrics().net_pnl
    assert stress.baskets[0].total_slippage_inr > baseline.baskets[0].total_slippage_inr


def test_valid_close_then_missing_exit_open_does_not_use_later_prices(rows):
    pair(rows, 25000, at(9, 36), [(50, 62), 62, None, 63])
    result = replay(rows)
    (trade,) = result.baskets
    assert trade.exit_decision_time == at(9, 37)
    assert trade.exit_reason is ExitReason.MISSING_DATA_INVALIDATION
    assert trade.exit_fill is None and result.sessions[0].session_locked
    assert result.metrics().profit_floor_breaches == 0
    assert result.metrics().net_pnl == 0 and result.metrics().invalidated == 1


@pytest.mark.parametrize("bearish", [False, True])
def test_signal_audit_and_exact_fill_prices(rows, bearish):
    if bearish:
        for day in (*WARM, DAY):
            rows[day, SPOT] = [candle(SPOT, b.timestamp, 50000 - b.close) for b in rows[day, SPOT]]
    # Distinguish the entry decision close from the next minute's open.
    rows[DAY, SPOT][21] = candle(SPOT, at(9, 36), 25007)
    pair(rows, 25000, at(9, 36), [(50, 62), 62, 63])
    rows[DAY, "25000PE"] = [
        candle("25000PE", at(9, 36) + i * MINUTE, price, 70) for i, price in enumerate([55, 70, 69])
    ]
    result = replay(rows)
    report = result.report()
    json.dumps(report)
    trade = report["trades"][0]
    pos = result.baskets[0].position
    audit = trade["entry_audit"]
    assert (trade["date"], trade["strike"], trade["expiry"]) == (str(DAY), "25000", str(DAYS[-1]))
    assert (trade["lots"], trade["quantity_per_leg"]) == (2, 150)
    assert trade["entry_spot"] == audit["close_t"] == ("24980" if bearish else "25020")
    assert trade["entry_spot_fill_open"] == "25007"
    assert trade["exit_spot"] == "25007"
    assert trade["exit_spot_fill_open"] == trade["entry_spot"]
    for event, fill in (("entry", pos.entry_fill), ("exit", result.baskets[0].exit_fill)):
        for side, leg in (("ce", fill.ce_fill), ("pe", fill.pe_fill)):
            assert D(trade[f"{event}_{side}_ref"]) == leg.reference_price
            assert D(trade[f"{event}_{side}_fill"]) == leg.fill_price
            assert leg.fill_price != leg.reference_price
    assert audit["signal_bar_close_time"] == trade["entry_decision"]
    assert audit["warmup_bars"] == 304 and audit["required_warmup_bars"] == 250
    assert audit["sessions_to_expiry"] == 4
    assert audit["setup"] == (
        "basket1_bearish_expansion" if bearish else "basket1_bullish_expansion"
    )
    assert D(audit["tr_threshold"]) == D("1.25") * D(audit["atr14_prev"])
    assert D(audit["u_level"]) == D(audit["orh"]) + D(".10") * D(audit["atr14_t"])
    assert D(audit["d_level"]) == D(audit["orl"]) - D(".10") * D(audit["atr14_t"])
    assert D(audit["estimated_entry_cost"]) == pos.entry_cash_outflow_inr
    assert D(audit["available_cash"]) == 100000
    assert all(c["passed"] is True for c in audit["checks"])
    (session,) = report["sessions"]
    assert session["date"] == str(DAY) and len(session["bars"]) == 75
    bar = session["bars"][3]
    assert bar["time"] == "09:35" and bar["fast"] == audit["ema20_t"]
    assert bar["adx"] == audit["adx14_t"] and bar["atr"] == audit["atr14_t"]
    assert session["bars"][0]["fast"] == audit["ema20_t_minus_3"]
    # A diagnostic failure must be observable independently of the execution result.
    edited = replace(result, entries=(replace(result.entries[0], cash=D(0)),))
    assert [
        c["name"] for c in edited.report()["trades"][0]["entry_audit"]["checks"] if not c["passed"]
    ] == ["Cash"]


def test_same_session_audit_preserves_pre_entry_budget_and_prior_session_lags(rows):
    pair(rows, 25000, at(9, 36), [(50, 62), 62, 62])
    pair(rows, 25100, at(10, 1), [50, 38, 38, 38])
    result = replay(rows)
    report = result.report()
    first, second = report["trades"]
    (session,) = report["sessions"]
    assert first["date"] == second["date"] == session["date"]
    assert [e["basket"] for e in session["options_at_events"]] == [1, 1, 2, 2]
    assert (second["basket"], second["lots"], second["quantity_per_leg"]) == (2, 1, 75)
    assert second["entry_ce_ref"] == "50" and second["exit_pe_ref"] == "38"
    audit = second["entry_audit"]
    assert audit["prior_basket_closed_at"] == first["exit"]
    assert audit["cooldown_minutes_elapsed"] == 22
    assert audit["daily_shutdown_clear"] is True
    assert audit["setup"] == "basket2_bullish_continuation"
    assert audit["breakout_level"] == "25021"
    assert audit["atr14_t_minus_3"] == session["bars"][5]["atr"]
    assert audit["adx14_t_minus_3"] == session["bars"][5]["adx"]
    assert D(audit["remaining_daily_risk_budget"]) == D(first["net_pnl"]) - 1500
    assert D(audit["available_cash"]) == 100000 + D(first["net_pnl"])
    assert D(audit["minimum_spread"]) == D("0.5") * D(audit["atr14_t"])
    for t in (first, second):
        for check in t["entry_audit"]["checks"]:
            assert check["passed"] is True
            assert all(key in t["entry_audit"] for key in check["fields"])


def test_invalid_trade_preserves_entry_audit_without_inventing_exit(rows):
    pair(rows, 25000, at(9, 36), [50])
    report = replay(rows).report()
    (invalid,) = report["invalid_baskets"]
    assert invalid["entry_ce_ref"] == "50" and invalid["entry_spot"] == "25020"
    assert invalid["entry_audit"]["basket"] == 1
    assert "exit_ce_fill" not in invalid and invalid["exit_spot_fill_open"] is None
    assert len(report["sessions"][0]["options_at_events"]) == 1
