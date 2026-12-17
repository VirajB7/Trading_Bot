# Offline replay for T10

From the repository root, run `.venv/bin/python3 -m engine.cli --help`.
The CLI reads local T4 data only. It makes no FYERS calls and places no orders.
The short T3 capture cannot establish common history or the 250-bar warmup.

## Prepare inputs

Use the [T4 pipeline](../data/T4_GUIDE.md) to supply the following files.

- Use a sourced trading calendar JSON that covers the history, optional warmup
  and enough later sessions to select expiries. Include holidays by omission.
- Supply the historical contract CSV with the listed strikes for each expiry,
  both rights, and date-effective lot and tick sizes. Selecting from a partial
  strike list can change the ATM strike.
- Supply a T4 cache root with completed one-minute spot and option chunks.
  Save the index of planned requests as a JSON array of `DownloadRequest.record()`
  values. For example, given your T4 requests, save the index with
  `write_json(Path("data_cache/requests.json"), [r.record() for r in requests])`
  using `data.storage.write_json`. The index contains metadata only.
  A single illustrative record in that array looks like this.

```json
[
  {
    "symbol": "NSE:NIFTY50-INDEX",
    "start": "2025-03-03T09:15:00+05:30",
    "end_exclusive": "2025-03-03T15:30:00+05:30",
    "expired": false,
    "timeframe": "1m"
  }
]
```

Choose the inclusive start and end of the **entire verified common history** once.
The first `floor(3 × sessions / 4)` exchange sessions are in sample. The rest
stay reserved. Keep requests on separate sides of that boundary. Training rejects
a requested chunk that would expose holdout prices before opening the file.
Missing spot sessions and corrupt or uncheckpointed requested chunks are errors.
A missing option series or minute remains missing.

## Run one command at a time

Set the paths, dates and capital for your data. These values are examples.
Omit `--warmup-from` if there is no earlier spot history. Signals then wait for
250 completed five-minute bars inside the trading window.

```sh
inputs=(
  --calendar data_cache/calendar.json --contracts data_cache/contracts.csv
  --cache data_cache/fyers --requests data_cache/requests.json
  --warmup-from 2025-02-24 --start 2025-03-03 --end 2025-06-30
  --capital 100000 --output-dir reports
)
```

Choose the command for the current step. Keep the same inputs throughout.

| Step | Command |
| --- | --- |
| In-sample baseline | `.venv/bin/python3 -m engine.cli in-sample "${inputs[@]}"` |
| Compare both modes in sample | `.venv/bin/python3 -m engine.cli compare "${inputs[@]}"` |
| In-sample 2× slippage | `.venv/bin/python3 -m engine.cli stress "${inputs[@]}" --mode fixed_inr` |
| Single final evaluation | `.venv/bin/python3 -m engine.cli oos "${inputs[@]}" --mode fixed_inr` |

Choose `fixed_inr` or `premium_pct` before the final evaluation. Only `oos`
trades the holdout. It starts a fresh account and warms up on all earlier
spot sessions, with no earlier orders, P&L or risk state. Repeating a command
replaces its reports. The CLI does not enforce a one-use lock.

## Read the reports

Open each `<run>-<mode>.json` via **Backtests → Load JSON report** in the
[offline dashboard](../strategy/DASHBOARD.md). The top-level fields describe
the combined account. The JSON also contains the following detail.

- `metrics.basket_1` and `metrics.basket_2` isolate each ordinal's contribution
  from the same run. Each drawdown series starts from the specified capital.
  For a separate simulation disabling re-entry, use `max_baskets_per_day=1`
  in `StrategyConfig` with `engine.run_replay`.
- Net expectancy is mean realized net INR per valid basket. Win rate counts
  strictly positive results. Both are zero with no trades. Profit factor is
  total net wins divided by absolute net losses, or JSON null without losses.
- Drawdown includes observed one-minute liquidation marks and settlements.
  The INR and percentage maxima are computed independently. Percentages use
  percentage points. A floor breach counts a target day that settles strictly
  below the floor. A floor exit can recover before the fill.
- `skips` records rejected setups at signal or fill time and preserves requested
  lots. `invalid_baskets` records missing prices after entry. Invalidations
  void the simulated debit and lock the day. Prior observed marks still affect
  risk and drawdown. Invalid baskets contribute no realized trade statistics.
- A decision at 09:35 uses data through the 09:34 minute and fills at the
  09:36 open. The last exposed minute before an exit fill is still monitored.
  For EOD the decision is at 15:14 and the fill is at the 15:15 open.

These are candle-based estimates. Review incomplete spot groups, skipped signals,
invalidations and shutdowns before interpreting performance.
