"""Account-wide drawdown guard shared across trading sessions."""

import json
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from models import (
    AccountState,
    ShutdownReason,
    ensure_ist,
    require_positive_decimal,
)


class DrawdownGuard:
    """Persist the peak and shutdown independently of daily state.

    Reuse AccountState across sessions. For process restarts supply a dedicated
    single-writer checkpoint path and the current reconciled account balances.
    Missing files are initialized on first use. Corrupt files must fail closed.
    """

    def __init__(self, account: AccountState, limit: Decimal, path: Path | None) -> None:
        self.account = account
        self.limit = limit
        self.path = path
        if path is not None and path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            peak = require_positive_decimal(Decimal(data["high_water_mark_inr"]), "saved peak")
            stopped = data["account_shutdown"]
            if not isinstance(stopped, bool):
                raise ValueError("Invalid saved shutdown flag")
            when = data["shutdown_at"]
            if when is not None:
                when = ensure_ist(datetime.fromisoformat(when))
            account.high_water_mark_inr = max(account.high_water_mark_inr, peak)
            if stopped:
                account.account_shutdown = True
                account.shutdown_reason = ShutdownReason.ACCOUNT_DRAWDOWN
                account.shutdown_at = when
        account.high_water_mark_inr = max(account.high_water_mark_inr, account.equity_inr)
        self._save(account)

    def _save(self, account: AccountState) -> None:
        if self.path is None:
            return
        data = {
            "high_water_mark_inr": str(account.high_water_mark_inr),
            "account_shutdown": account.account_shutdown,
            "shutdown_at": account.shutdown_at.isoformat() if account.shutdown_at else None,
        }
        with TemporaryDirectory(dir=self.path.parent) as directory:
            tmp = Path(directory) / "drawdown.json"
            tmp.write_text(json.dumps(data), encoding="utf-8")
            tmp.replace(self.path)

    def check(self, now: datetime) -> bool:
        """Check current net equity and preserve the first breach time."""
        account = self.account
        if account.account_shutdown:
            return True
        if account.equity_inr > account.high_water_mark_inr:
            account.high_water_mark_inr = account.equity_inr
            self._save(account)
        elif account.drawdown_inr >= account.high_water_mark_inr * self.limit:
            account.account_shutdown = True
            account.shutdown_reason = ShutdownReason.ACCOUNT_DRAWDOWN
            account.shutdown_at = now
            self._save(account)
        return account.account_shutdown

    def reset(self) -> None:
        """Start a new drawdown period at current positive equity."""
        account = self.account
        if (
            not account.account_shutdown
            or account.shutdown_reason is not ShutdownReason.ACCOUNT_DRAWDOWN
        ):
            raise ValueError("No drawdown shutdown to reset")
        # A failed checkpoint write must leave the in-memory shutdown in force.
        peak = require_positive_decimal(account.equity_inr, "equity_inr")
        self._save(
            replace(
                account,
                high_water_mark_inr=peak,
                account_shutdown=False,
                shutdown_at=None,
                shutdown_reason=None,
            )
        )
        account.high_water_mark_inr = peak
        account.account_shutdown = False
        account.shutdown_at = None
        account.shutdown_reason = None
