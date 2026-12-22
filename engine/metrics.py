"""Acceptance metrics on settled baskets and the intraday liquidation path."""

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from data.storage import write_json
from models import (
    IST,
    ZERO,
    AccountState,
    BasketFill,
    BasketNumber,
    Candle,
    ClosedBasketResult,
    DailySessionState,
    EntryReason,
    OpenBasketPosition,
    OpeningRange,
    StrategyConfig,
)
from strategy.entries import Observation
from strategy.v2 import StrategyV2Config


def _price(value: Decimal | None) -> str | None:
    return format(value, "f") if value is not None else None


@dataclass(frozen=True)
class EntryAudit:
    """Decision-time inputs only. Never inspect a later candle to explain a signal."""

    history: tuple[Observation, ...]
    opening: OpeningRange
    prior_exit: datetime | None
    clear: bool
    budget: Decimal
    cash: Decimal
    sessions_left: int
    signal_risk: Decimal

    def report(self, pos: OpenBasketPosition, cfg: StrategyConfig) -> dict[str, Any]:
        now = pos.entry_decision_time
        first = pos.basket_number is BasketNumber.FIRST
        bull = pos.entry_reason in (
            EntryReason.BASKET1_BULLISH_EXPANSION,
            EntryReason.BASKET2_BULLISH_CONTINUATION,
        )
        cur, prev, lag = (self.history[i][1] for i in (-1, -2, -4))
        close, fast, slow, atr, adx = cur.close, cur.ema20, cur.ema50, cur.atr14, cur.adx14
        threshold = Decimal(20 if first else 25)
        window = (
            f"{cfg.first_entry_start:%H:%M} ≤ t ≤ {cfg.first_entry_end:%H:%M}"
            if first
            else f"t < {cfg.second_entry_cutoff:%H:%M}"
        )
        values = dict(
            basket=pos.basket_number.value,
            setup=pos.entry_reason.value,
            signal_bar_close_time=_label(cur.close_time),
            warmup_bars=cur.completed_warmup_candles,
            required_warmup_bars=cfg.warmup_candles,
            entry_window=window,
            expiry=str(pos.ce_contract.expiry),
            sessions_to_expiry=self.sessions_left,
            strike=pos.ce_contract.strike,
            spot_close_t=close,
            close_t=close,
            close_prev=prev.close,
            adx14_t=adx,
            adx_threshold=threshold,
            atr14_t=atr,
            ema20_t=fast,
            ema50_t=slow,
            ema20_t_minus_3=lag.ema20,
            daily_shutdown_clear=self.clear,
            signal_planned_risk=self.signal_risk,
            planned_risk=pos.planned_risk_inr,
            remaining_daily_risk_budget=self.budget,
            available_cash=self.cash,
            estimated_entry_cost=pos.entry_cash_outflow_inr,
        )
        checks = []

        def check(name: str, formula: str, passed: bool, *keys: str) -> None:
            checks.append(dict(name=name, formula=formula, passed=passed, fields=list(keys)))

        check(
            "Signal close",
            "Completed bar closes at decision",
            cur.close_time == now,
            "signal_bar_close_time",
        )
        check(
            "Warmup",
            "Completed bars ≥ required",
            cur.is_warmed_up and cur.completed_warmup_candles >= cfg.warmup_candles,
            "warmup_bars",
            "required_warmup_bars",
        )
        check(
            "Entry window",
            window,
            cfg.first_entry_start <= now.time() <= cfg.first_entry_end
            if first
            else now.time() < cfg.second_entry_cutoff,
            "signal_bar_close_time",
        )
        check(
            "Expiry",
            f"Sessions after today ≥ {cfg.min_expiry_sessions_after_today}",
            self.sessions_left >= cfg.min_expiry_sessions_after_today,
            "expiry",
            "sessions_to_expiry",
        )
        check(
            "Shutdown controls", "Daily and account locks clear", self.clear, "daily_shutdown_clear"
        )
        check("Trend strength", f"ADX14 ≥ {threshold}", adx >= threshold, "adx14_t")
        if first:
            upper = self.opening.high + Decimal("0.10") * atr
            lower = self.opening.low - Decimal("0.10") * atr
            minimum = Decimal("1.25") * prev.atr14
            values.update(
                orh=self.opening.high,
                orl=self.opening.low,
                u_level=upper,
                d_level=lower,
                tr_t=cur.true_range,
                atr14_prev=prev.atr14,
                tr_threshold=minimum,
            )
            check(
                "Range expansion",
                "TR ≥ 1.25 × previous ATR14",
                cur.true_range >= minimum,
                "tr_t",
                "atr14_prev",
                "tr_threshold",
            )
            check(
                "Opening range",
                "U = ORH + 0.10 × ATR14" if bull else "D = ORL − 0.10 × ATR14",
                self.opening.session_date == now.date() and self.opening.frozen_at <= now,
                "orh",
                "orl",
                "atr14_t",
                "u_level" if bull else "d_level",
            )
            check(
                "Breakout",
                "Previous close ≤ U < close" if bull else "Previous close ≥ D > close",
                prev.close <= upper < close if bull else prev.close >= lower > close,
                "close_prev",
                "u_level" if bull else "d_level",
                "close_t",
            )
        else:
            elapsed = (now - self.prior_exit) // timedelta(minutes=1) if self.prior_exit else None
            prior = self.history[-13:-1]
            level = max(b.high for b, _ in prior) if bull else min(b.low for b, _ in prior)
            spread = abs(fast - slow)
            minimum = Decimal("0.5") * atr
            values.update(
                cooldown_minutes_elapsed=elapsed,
                required_cooldown_minutes=cfg.second_entry_cooldown_minutes,
                prior_basket_closed_at=_label(self.prior_exit) if self.prior_exit else None,
                adx14_t_minus_3=lag.adx14,
                atr14_t_minus_3=lag.atr14,
                ema_spread=spread,
                minimum_spread=minimum,
                breakout_level=level,
            )
            check(
                "Cooldown",
                f"Minutes since exit ≥ {cfg.second_entry_cooldown_minutes}",
                elapsed is not None
                and self.prior_exit.date() == now.date()
                and elapsed >= cfg.second_entry_cooldown_minutes,
                "prior_basket_closed_at",
                "cooldown_minutes_elapsed",
            )
            check(
                "Rising ADX", "ADX14[t] > ADX14[t−3]", adx > lag.adx14, "adx14_t", "adx14_t_minus_3"
            )
            check(
                "Rising ATR", "ATR14[t] > ATR14[t−3]", atr > lag.atr14, "atr14_t", "atr14_t_minus_3"
            )
            check(
                "EMA separation",
                "|EMA20 − EMA50| ≥ 0.5 × ATR14",
                spread >= minimum,
                "ema_spread",
                "atr14_t",
                "minimum_spread",
            )
            check(
                "Continuation",
                "Close > prior 12 highs" if bull else "Close < prior 12 lows",
                len(prior) == 12 and (close > level if bull else close < level),
                "close_t",
                "breakout_level",
            )
        check(
            "Trend alignment",
            "Close > EMA20 > EMA50" if bull else "Close < EMA20 < EMA50",
            close > fast > slow if bull else close < fast < slow,
            "close_t",
            "ema20_t",
            "ema50_t",
        )
        check(
            "EMA slope",
            "EMA20[t] > EMA20[t−3]" if bull else "EMA20[t] < EMA20[t−3]",
            fast > lag.ema20 if bull else fast < lag.ema20,
            "ema20_t",
            "ema20_t_minus_3",
        )
        check(
            "Daily risk",
            "Signal and fill risk ≤ remaining budget",
            max(self.signal_risk, pos.planned_risk_inr) <= self.budget,
            "signal_planned_risk",
            "planned_risk",
            "remaining_daily_risk_budget",
        )
        check(
            "Cash",
            "Entry debit including fees ≤ available cash",
            pos.entry_cash_outflow_inr <= self.cash,
            "estimated_entry_cost",
            "available_cash",
        )
        return {
            **{k: _price(v) if isinstance(v, Decimal) else v for k, v in values.items()},
            "checks": checks,
        }


@dataclass(frozen=True)
class SessionAudit:
    day: date
    opening: OpeningRange
    observations: tuple[Observation, ...]
    events: tuple[Candle, ...]

    def report(self) -> dict[str, Any]:
        bars = [
            dict(
                time=b.close_time.strftime("%H:%M"),
                o=_price(b.open),
                h=_price(b.high),
                l=_price(b.low),
                c=_price(b.close),
                fast=_price(s.ema20),
                slow=_price(s.ema50),
                atr=_price(s.atr14),
                adx=_price(s.adx14),
            )
            for b, s in self.observations
        ]
        return dict(
            date=str(self.day),
            orh=_price(self.opening.high),
            orl=_price(self.opening.low),
            bars=bars,
            options_at_events=[],
        )


def _leg_prices(prefix: str, fill: BasketFill) -> dict[str, str]:
    return {
        f"{prefix}_{side}_{kind}": format(price, "f")
        for side, leg in (("ce", fill.ce_fill), ("pe", fill.pe_fill))
        for kind, price in (("ref", leg.reference_price), ("fill", leg.fill_price))
    }


@dataclass(frozen=True)
class SkippedEntry:
    decision_time: datetime
    basket_number: BasketNumber
    lots: int
    stage: str
    reason: str


@dataclass(frozen=True)
class Mark:
    """Cumulative net P&L of one basket at a close or its final settlement."""

    when: datetime
    number: BasketNumber
    pnl: Decimal
    settled: bool = False
    stop_pnl: Decimal | None = None


@dataclass(frozen=True)
class EquityPoint:
    when: datetime
    equity: Decimal
    drawdown_inr: Decimal
    drawdown_pct: Decimal


@dataclass(frozen=True)
class Metrics:
    trades: int
    invalidated: int
    net_pnl: Decimal
    expectancy: Decimal
    win_rate_pct: Decimal
    profit_factor: Decimal | None
    max_drawdown_inr: Decimal
    max_drawdown_pct: Decimal
    skipped_entries: int
    skipped_by_reason: dict[str, int]
    profit_floor_breaches: int


@dataclass(frozen=True)
class ReplayResult:
    config: StrategyConfig
    warmup_sessions: tuple[date, ...]
    sessions: tuple[DailySessionState, ...]
    account: AccountState
    skipped: tuple[SkippedEntry, ...]
    marks: tuple[Mark, ...]
    incomplete_spot_groups: tuple[datetime, ...]
    entries: tuple[EntryAudit, ...] = ()
    session_audits: tuple[SessionAudit, ...] = ()

    @property
    def trade_sessions(self) -> tuple[date, ...]:
        return tuple(day.session_date for day in self.sessions)

    @property
    def baskets(self) -> tuple[ClosedBasketResult, ...]:
        return tuple(b for day in self.sessions for b in day.closed_baskets)

    def curve(self, number: BasketNumber | None = None) -> list[EquityPoint]:
        """Rebase each contribution series to starting capital, including open marks."""
        cash = peak = self.config.starting_capital_inr
        start = datetime.combine(self.sessions[0].session_date, time(9, 15), IST)
        points = [EquityPoint(start, cash, ZERO, ZERO)]
        for mark in self.marks:
            if number is not None and mark.number is not number:
                continue
            equity = cash + mark.pnl
            peak = max(peak, equity)
            dd = peak - equity
            points.append(EquityPoint(mark.when, equity, dd, 100 * dd / peak))
            if mark.settled:
                cash = equity
        return points

    def metrics(self, number: BasketNumber | None = None) -> Metrics:
        """Filter actual trades by ordinal. Invalid results do not count as breakevens."""
        selected = [b for b in self.baskets if number is None or b.position.basket_number is number]
        pnl = [b.net_pnl_inr for b in selected if b.data_valid]
        wins = [value for value in pnl if value > ZERO]
        losses = -sum((value for value in pnl if value < ZERO), ZERO)
        # Known sale proceeds survive runner invalidation in account returns.
        # Trade statistics still use only complete, valid observations.
        net = sum(pnl, ZERO)
        settled_invalid = sum(
            (b.net_pnl_inr for b in selected if not b.data_valid and b.partial_exit), ZERO
        )
        curve = self.curve(number)
        skips = Counter(
            s.reason for s in self.skipped if number is None or s.basket_number is number
        )
        # Count a realized shortfall once per target day, attributed to the
        # settling basket, even if a gap crossed a higher-priority risk limit.
        breaches = sum(
            day.daily_target_hit
            and day.realized_pnl_inr < self.config.post_target_profit_floor_inr
            and any(
                b.data_valid and (number is None or b.position.basket_number is number)
                for b in day.closed_baskets[-1:]
            )
            for day in self.sessions
        )
        return Metrics(
            trades=len(pnl),
            invalidated=len(selected) - len(pnl),
            net_pnl=net + settled_invalid,
            expectancy=net / len(pnl) if pnl else ZERO,
            win_rate_pct=Decimal(100 * len(wins)) / len(pnl) if pnl else ZERO,
            profit_factor=sum(wins, ZERO) / losses if losses else None,
            max_drawdown_inr=max(p.drawdown_inr for p in curve),
            max_drawdown_pct=max(p.drawdown_pct for p in curve),
            skipped_entries=skips.total(),
            skipped_by_reason=dict(skips),
            profit_floor_breaches=breaches,
        )

    def report(self) -> dict[str, Any]:
        """Dashboard-compatible JSON with flat combined metrics and audit detail."""

        def summary(number: BasketNumber | None) -> dict[str, Any]:
            return {
                key: format(value, "f") if isinstance(value, Decimal) else value
                for key, value in vars(self.metrics(number)).items()
            }

        groups = {
            "basket_1": summary(BasketNumber.FIRST),
            "basket_2": summary(BasketNumber.SECOND),
            "combined": summary(None),
        }
        trades, invalid = [], []
        entries = {a.history[-1][1].close_time: a for a in self.entries}
        sessions = {s.day: s.report() for s in self.session_audits}
        opens = {b.timestamp: b.open for s in self.session_audits for b in s.events}
        closes = {b.close_time: b.close for s in self.session_audits for b in s.events}
        stops = {(m.when, m.number): m.stop_pnl for m in self.marks if m.stop_pnl is not None}
        for result in self.baskets:
            pos = result.position
            day = pos.entry_fill_time.date()
            audit = entries.get(pos.entry_decision_time)
            row = {
                "date": str(day),
                "strike": _price(pos.ce_contract.strike),
                "expiry": str(pos.ce_contract.expiry),
                "setup": pos.entry_reason.value,
                "entry_audit": audit.report(pos, self.config) if audit else None,
                "entry_spot": _price(closes.get(pos.entry_decision_time)),
                "entry_spot_fill_open": _price(opens.get(pos.entry_fill_time)),
                "exit_spot": _price(closes.get(result.exit_decision_time)),
                "exit_spot_fill_open": _price(opens.get(result.exit_fill.fill_time))
                if result.exit_fill
                else None,
                **_leg_prices("entry", pos.entry_fill),
                "entry": _label(pos.entry_fill_time),
                "entry_decision": _label(pos.entry_decision_time),
                "exit_decision": _label(result.exit_decision_time),
                "reason": result.exit_reason.value,
                "basket": pos.basket_number.value,
                "ce": pos.ce_contract.contract_id,
                "pe": pos.pe_contract.contract_id,
                "lots": pos.lots,
                "quantity_per_leg": pos.quantity_per_leg,
                "planned_risk": format(pos.planned_risk_inr, "f"),
                "planned_target": format(pos.planned_target_inr, "f"),
            }
            if self.config.raw_loss_limits:
                row["premium_pnl"] = _price(result.premium_pnl_inr)
                row["stop_pnl_at_decision"] = _price(
                    stops.get((result.exit_decision_time, pos.basket_number))
                )
            partial = result.partial_exit
            if partial:
                row["partial_exit"] = {
                    "decision": _label(partial.decision_time),
                    "fill": _label(partial.fill.fill_time),
                    "lots": 1,
                    "quantity_per_leg": pos.ce_contract.lot_size,
                    "realized_pnl": _price(partial.realized_pnl_inr),
                    "runner_baseline": _price(partial.runner_baseline_inr),
                    "runner_stop": _price(self.config.second_basket_risk_inr),
                    **_leg_prices("partial", partial.fill),
                }
                row["exit_lots"] = 1 if result.exit_fill else 0
            if day in sessions:
                for kind, fill in (
                    ("entry", pos.entry_fill),
                    ("partial", partial.fill if partial else None),
                    ("exit", result.exit_fill),
                ):
                    if fill:
                        sessions[day]["options_at_events"].append(
                            dict(
                                time=_label(fill.fill_time),
                                basket=pos.basket_number.value,
                                event=kind,
                                **_leg_prices(kind, fill),
                            )
                        )
            if result.data_valid and result.exit_fill is not None:
                trades.append(
                    {
                        **row,
                        **_leg_prices("exit", result.exit_fill),
                        "total_costs": _price(
                            result.non_slippage_costs_inr + result.total_slippage_inr
                        ),
                        "exit": _label(result.exit_fill.fill_time),
                        "net_pnl": format(result.net_pnl_inr, "f"),
                        "slippage": format(result.total_slippage_inr, "f"),
                        "fees": format(result.non_slippage_costs_inr, "f"),
                    }
                )
            else:
                if partial:
                    row.update(
                        settled_net_pnl=_price(result.net_pnl_inr),
                        fees=_price(result.non_slippage_costs_inr),
                        slippage=_price(result.total_slippage_inr),
                    )
                invalid.append({**row, "detail": result.invalidation_reason})
        return {
            **groups["combined"],
            **(
                {
                    "strategy": "v2",
                    "loss_basis": "raw_premium",
                    "round_trip_inr": _price(self.config.backtest_round_trip_inr),
                    "available_cash_inr": _price(self.account.available_cash_inr),
                    "equity_inr": _price(self.account.equity_inr),
                }
                if isinstance(self.config, StrategyV2Config)
                else {}
            ),
            "metrics": groups,
            "risk_mode": self.config.risk_mode.value,
            "starting_capital_inr": format(self.config.starting_capital_inr, "f"),
            "slippage_multiplier": format(self.config.slippage_multiplier, "f"),
            "warmup_sessions": [d.isoformat() for d in self.warmup_sessions],
            "trade_sessions": [d.isoformat() for d in self.trade_sessions],
            "account_shutdown_at": (
                _label(self.account.shutdown_at) if self.account.shutdown_at else None
            ),
            "incomplete_spot_groups": [_label(t) for t in self.incomplete_spot_groups],
            "daily": [
                {
                    "date": day.session_date.isoformat(),
                    "net_pnl": format(day.realized_pnl_inr, "f"),
                    "baskets_entered": day.baskets_entered,
                    "daily_target_hit": day.daily_target_hit,
                    "session_locked": day.session_locked,
                    "lock_reason": day.lock_reason.value if day.lock_reason else None,
                }
                for day in self.sessions
            ],
            "curve": [
                {
                    "time": _label(p.when),
                    "equity": format(p.equity, "f"),
                    "drawdown_pct": format(p.drawdown_pct, "f"),
                }
                for p in self.curve()
            ],
            "sessions": list(sessions.values()),
            "trades": trades,
            "invalid_baskets": invalid,
            "skips": [
                {
                    "decision": _label(s.decision_time),
                    "basket": s.basket_number.value,
                    "lots": s.lots,
                    "stage": s.stage,
                    "reason": s.reason,
                }
                for s in self.skipped
            ],
        }

    def export_json(self, path: Path) -> None:
        write_json(path, self.report())


def _label(when: datetime) -> str:
    return when.strftime("%Y-%m-%d %H:%M")
