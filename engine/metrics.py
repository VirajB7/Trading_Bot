"""Acceptance metrics on settled baskets and the intraday liquidation path."""

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any

from data.storage import write_json
from models import (
    IST,
    ZERO,
    AccountState,
    BasketNumber,
    ClosedBasketResult,
    DailySessionState,
    StrategyConfig,
)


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
        net = sum(pnl, ZERO)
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
            net_pnl=net,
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
        for result in self.baskets:
            pos = result.position
            row = {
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
            if result.data_valid and result.exit_fill is not None:
                trades.append(
                    {
                        **row,
                        "exit": _label(result.exit_fill.fill_time),
                        "net_pnl": format(result.net_pnl_inr, "f"),
                        "slippage": format(result.total_slippage_inr, "f"),
                        "fees": format(result.non_slippage_costs_inr, "f"),
                    }
                )
            else:
                invalid.append({**row, "detail": result.invalidation_reason})
        return {
            **groups["combined"],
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
