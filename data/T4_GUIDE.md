# T4 data pipeline

## Prepare the T10 inputs

Run from the repository root with `FYERS_CLIENT_ID` and `FYERS_ACCESS_TOKEN`
in the environment or the local ignored `.env`. Environment values take
precedence. The CLI reads simple `KEY=value` lines, with optional quotes and
`export`. Preparation never executes the file or writes credentials.

To renew an expired token with the existing app ID, app secret and token
entry in `.env`, run `.venv/bin/python3 -m data.login --update-env`. Sign in
with FYERS, then paste the **entire redirected URL** into the hidden terminal
prompt. The helper exchanges the temporary `auth_code` and updates the token
entry. Pasting the code directly into `.env` causes HTTP 401. If the app uses
a custom callback, pass the exact registered URL with `--redirect-uri`.

```sh
.venv/bin/python3 -m data.prepare prepare
.venv/bin/python3 -m data.prepare fetch-options --dry-run
```

**Preparation has an expired-history budget of zero.** It uses active NIFTY
spot history and FYERS expiry and contract discovery. The dry run reads local
metadata only, requires no credentials and makes no changes. Neither step
runs a backtest.

By default, the probe covers 365 calendar days ending yesterday in IST.
Use `--end YYYY-MM-DD`, `--lookback-days 1..365`, and `--warmup-sessions 5`
to pin the inputs. The printed replay dates and `holdout_start` also appear in
`data_cache/option_plan.json`. Keep them fixed throughout T10.

- Review every reported weekday with no regular spot bars. The calendar
  includes only observed sessions through the requested end. A partial session
  contributes only complete five-minute groups. The reserved sessions must
  supply at least 250 groups, with at least two later eligible trading sessions.
- [FYERS discovery](https://fyers.in/api-docs/v3/api/market-data/expired-fo-data/)
  covers expired contracts. If recent spot sessions lack two subsequent
  sessions through the last listed expiry, the CLI reports the shorter replay
  window and retains all observed spot history. It partitions eligible dates
  with the engine's chronological 75%/25% split.
- The calendar extends 21 days past the requested end for expiry counting.
  Expiry discovery stops at yesterday IST or the calendar end, whichever
  comes first. Supply `--holidays PATH` with an array of ISO dates in JSON or one ISO date
  per text line. Check the projected weekdays against the exchange calendar.
  A listed expiry missing from the session list stops preparation for review.
- The CLI preserves exact listed IDs. Weekly and monthly NIFTY lots follow
  [NSE/FAOP/70616](https://nsearchives.nseindia.com/content/circulars/FAOP70616.pdf)
  using 75 through the 2025-12-30 expiry and 65 from 2026-01-01. The 0.05 tick
  is the project's explicit input. The CSV effective date is the start of
  replay applicability, not evidence of each strike's listing date. Review
  these assumptions when extending the history or if exchange rules change.
- `--lot-rules PATH` replaces the whole rule table. Use a CSV with columns
  `expiry_from,expiry_through,lot_size,tick_size,source` or a JSON array of
  objects with the same keys. Both dates are inclusive. Each requested
  expiry must match exactly one sourced row. Use decimal strings for ticks.

The plan includes both legs of every qualifying first setup and all spot
continuations from 09:55 through 13:55 on those days. It never checks option
prices, actual exits, or performance. Multiple signals can therefore plan more
strikes than replay will trade. Each fixed-symbol chunk covers at most 90
calendar days and stays on one side of the holdout.

## Download options and resume

**The following commands spend expired-history allowance.** Run the first
command on successive days until the training window has zero remaining.
Fetch the holdout separately when ready. Omit `--window` to download both.

```sh
.venv/bin/python3 -m data.prepare fetch-options --window train --max-requests 10
.venv/bin/python3 -m data.prepare fetch-options --window oos
```

Use `--max-requests 1` through `10` to cap one invocation. The shared cache
also enforces [FYERS Standard's daily limit](https://support.fyers.in/portal/en/kb/articles/what-are-the-fyers-api-rate-limits-for-standard-and-prime-plans).
Allow for calls from other tools on the same account. To prioritize recent
months use `--from-date YYYY-MM-DD`. This selects chunks ending on or after
the date and processes the newest first. Remove the filter to finish older
chunks. The summary shows both the selected and total remaining counts.
An empty successful response counts as a completed request and needs review.
Completion alone does not establish matching CE/PE coverage.

| Default path | Purpose |
| --- | --- |
| `data_cache/fyers/` | Replay artifacts, account ledger, expiry snapshots and validated listings |
| `data_cache/fyers-spot-probes/` | Original spot probes used for local splitting and offline rebuilding |
| `data_cache/calendar.json` | Observed sessions, projected dates, expiry dates and provenance |
| `data_cache/contracts.csv` | Listed contracts and sourced specifications |
| `data_cache/option_plan.json` | Fixed dates, spot index and planned option requests by window |
| `data_cache/requests.json` | Completed replay requests, updated atomically after each success |

Use `prepare --output-dir DIR` for another output directory. Its default
cache is `DIR/fyers`. Pass matching `--cache`, `--plan`, and `--requests`
paths to `fetch-options`. Keep the same account cache across all invocations.
For an interrupted run, repeat the same command. If the cache checkpoint
was written before the index update, the next fetch repairs the index
without another API call. Use `prepare --offline` with the original explicit
end date, lookback and other inputs to rebuild from cached probes, expiry
snapshot and listings without credentials. Missing inputs stop the rebuild.

Pass the printed `--warmup-from`, `--start`, `--end`, the four replay paths
and your chosen capital to [engine.cli](../engine/README.md). Check incomplete
groups and missing prices before interpreting any result. Reserve the OOS
evaluation until after the in-sample checks.

## Functions and focused tests

| Order | Function | Targeted test file |
| --- | --- | --- |
| 1 | `cache.needs_download` | `tests/data/test_t4_cache.py` |
| 2 | `cache.reserve_quota` | `tests/data/test_t4_cache.py` |
| 3 | `cache.mark_complete` | `tests/data/test_t4_cache.py` |
| 4 | `metadata.lookup_contract` | `tests/data/test_t4_metadata.py` |
| 5 | `metadata.sessions_between` | `tests/data/test_t4_metadata.py` |
| 6 | `series.synchronize_minutes` | `tests/data/test_t4_series.py` |
| 7 | `series.aggregate_spot_five_minutes` | `tests/data/test_t4_series.py` |
| 8 | `quality.build_quality_report` | `tests/data/test_t4_quality.py` |
| 9 | Preparation, offline planning and quota-limited resume | `tests/data/test_prepare.py` |

The T4 series functions are the pipeline entry points. Calendar eligibility and
ATM selection belong to T6. T4 provides dated contracts, trading sessions, and
explicit expiry dates.

Run the offline suite and scoped lint:

```sh
.venv/bin/python3 -m pytest -q
.venv/bin/ruff check data tests/data
```

The offline tests cover all eight functions, plus cache I/O, quota handling
across restarts, and comparison with the captured FYERS five-minute spot bars.

## Usage and operational boundaries

- `storage.py`: atomic UTF-8 JSON, exact Decimal serialization, shared-model
  candle serialization, and an exclusive local process lock.
- `cache.py`: canonical fixed-symbol/range identities, FYERS epoch parameters,
  safe read-only transport injection, allowlisted raw + normalized artifacts,
  durable state I/O, and downloader orchestration. A successful no-data response
  is an empty cached result; transport failures are never relabeled no-data.
- `metadata.py`: strict CSV/JSON loaders with mandatory provenance and no
  historical lot/tick defaults. Test metadata and holidays are synthetic.
- `series.py`: exact minute joins for fixed symbols and completed five-minute
  spot OHLCV, with explicit missing data.
- `quality.py`: coverage, missing-leg and duplicate diagnostics, and JSON reports.

All cooperating processes for **one account must use one root**, including one
quota ledger and lock. Before the first T4 run, seed the ledger's dated attempt
count with known external usage, under the account lock. T3 recorded four
successful expired requests on **2026-12-10**, preceded by a 429; that failed
run's expired usage is not established. Four is a known minimum, not evidence
that six calls remain. If total usage is unknown, conservatively record ten for
that date or wait for the next IST date. The T3 CLI does not use this ledger;
other machines/applications are also invisible to it.

Reservation is persisted before transport. Failures, empty responses, and
unknown outcomes consume reserved allowance. No automatic retries/refunds.
The T3 client retains request pacing and its in-process 429 latch. The disk
ledger enforces the configured ten-per-day assumption; it cannot discover broker
account usage or unverified provider reset rules. A restarted client still needs
operator attention after a provider rate-limit error.

A crash after artifact persistence but before checkpoint persistence can cause
one repeat request on resume, within remaining quota. A completed checkpoint
whose artifact is missing/corrupt fails closed for inspection. Malformed state
also fails closed; deleting it would lose quota evidence. Filesystem locks
coordinate local processes only, not independent cloud machines.

The [T3 capture](T3_VERIFICATION.md) establishes only a 30-minute common
window. Offline tests use synthetic sessions and the existing captured
fixture. They do not establish current broker access or full-year coverage.
