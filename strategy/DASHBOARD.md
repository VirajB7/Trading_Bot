# Offline session review

From the repository root run

```sh
.venv/bin/python3 -m strategy.dashboard
open strategy/reports/dashboard.html
```

The generated page is self-contained and ignored by Git. Regenerate it after changing
inputs. No credentials, broker requests, third-party scripts or server are needed.
It opens on the sanitized FYERS capture from 25 November 2026. Choose **Demo**
to inspect synthetic prices with four prior sessions of warmup. Never use the
demo for performance analysis.

Pass one or more chronological, non-overlapping T3 sample files as positional
arguments, e.g. ` .venv/bin/python3 -m strategy.dashboard data/sample.json`.
Only the supplied windows count toward warmup and gap reporting. Supply contiguous
regular-session history for meaningful indicator comparisons. T4 cache artifacts
use a different format. The viewer assumes each sample describes one fixed pair.

Hover for close-time readings in IST. The top cards show the end of the window.
The option sum uses simultaneous closes per unit. Chart coordinates and labels
use browser numbers rounded for display. The source calculations use Decimal.

## Backtest import

Choose **Backtests → Load JSON report**. This provisional format is for display
only until the T9 exporter exists. The viewer trusts the supplied summary and
does not compute metrics or verify accounting. Use decimal strings in INR,
percentage points (5 means 5%), and chronological curve points with short
IST labels. Points are equally spaced. Example with invented values for UI testing

```json
{
  "net_pnl": "-100.00",
  "win_rate_pct": "0",
  "max_drawdown_pct": "0.10",
  "expectancy": "-100",
  "curve": [
    {"time": "09:35", "equity": "100000", "drawdown_pct": "0"},
    {"time": "10:10", "equity": "99900", "drawdown_pct": "0.10"}
  ],
  "trades": [
    {"entry": "09:35", "exit": "10:10", "reason": "Example", "net_pnl": "-100"}
  ]
}
```
