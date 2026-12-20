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

## Inspect a backtest

Choose **Backtests → Load JSON report** and select an [engine replay export](../engine/README.md).
Alternatively, embed a report when generating the offline page. Replace the path
below with your own file. The generated HTML contains the full report.

```sh
.venv/bin/python3 -m strategy.dashboard --report reports/in-sample-fixed_inr.json
open strategy/reports/dashboard.html
```

- **Session** opens the first traded date. Teal B1 and purple B2 markers show
  the fill minute in its five-minute candle. Hover or select a marker for
  both legs, costs and P&L. IN means entry, OUT means exit and L means lots.
  Candle labels are IST close times. Dashed lines show the opening high and low.
- **Why did we enter?** shows each rule, its exact inputs and the replay's
  pass/fail result. The prior 12 bars may include the preceding session.
  Check the signal time separately from the later fill. Cash required is
  the modeled entry debit including fees. Percentage risk can change at fill.
- **Trades** lists all sessions by default. Filter by date or click a row
  to inspect its session. Scroll horizontally for exit details and net P&L.
  Invalid baskets have no exit fill or realized P&L. Expand **Equity and
  drawdown** for the full run. Filtering never changes the summary.
- Older reports retain their original metrics. A dash indicates unavailable
  data. Regenerate the replay with the updated engine to obtain missing audits.

## Report fields

Each trade links to `sessions` by ISO `date`. Sessions contain `orh`, `orl`,
completed `bars` (OHLC, EMA20/50, ATR14 and ADX14) and `options_at_events`.
Both valid trades and `invalid_baskets` include `entry_audit`. Its `checks`
contain a name, formula, Boolean `passed`, and `fields` referencing the
snapshot's values. The viewer displays these checks without rerunning the strategy.

`entry_spot` and `exit_spot` are decision closes. The corresponding
`*_spot_fill_open` fields are minute opens. For each event and leg, e.g.
`entry_ce_ref` and `entry_ce_fill`, the reference is raw and the fill includes
slippage. `total_costs` combines fees and slippage for display. Net P&L already
includes both. Monetary and indicator values are decimal strings. Missing
prices remain null or absent.
