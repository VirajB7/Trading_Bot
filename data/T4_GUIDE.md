# T4 data pipeline

T4 implements the offline data pipeline and resumable FYERS history downloader.
Historical metadata and live coverage still depend on the data supplied.

## Handoff to Antigravity

The T4 implementation on `feat/t4-data-pipeline` is ready for review. The full
T4 diff starts at the last pre-T4 commit, `69dd72e`. From the repository root,
run `git diff 69dd72e -- data tests/data` to include both committed work and
current local edits.

- **Quota and resume.** Check that an expired-history attempt is persisted
  before transport, failed requests consume the reserved allowance, and valid
  completed chunks resume without another request. Cooperating processes
  share one cache root per account.
- **Dated metadata.** Check the exclusive end of each metadata record, rejection
  of missing or ambiguous records, and session counting after the start date
  through the end date using the supplied exchange calendar.
- **Replay inputs.** Check exact timestamp joins on fixed option symbols,
  missing option minutes as `None`, and five-minute spot bars emitted only when
  all five constituent minutes exist and the bar closes by the requested cutoff.
  The replay engine owns invalidating baskets that need missing prices.
- **Verification.** All 171 tests passed, and Ruff passed within `data/` and
  `tests/data/`. The 25 November 2026 FYERS capture from 09:15 through 09:45 IST
  yielded 30 of 30 complete spot/CE/PE minutes. All six aggregated spot bars
  matched FYERS, with zero incomplete spot groups or missing leg pairs.
- **Open items.** A broader backtest needs verified historical lot sizes, tick
  sizes, and an exchange calendar. The captured window is the only verified
  common coverage.

## Preflight through T3

Before adding T4, the existing suite passed: **70 tests**. This includes six
shared-model tests and the sanitized actual FYERS capture regression checks.
`ruff check data tests/data` also passed. No T3 download needs repeating.

Repository-wide `ruff check .` found 13 pre-existing style violations: eight
UP042 enum suggestions in `models.py` and five E501 lines in
`tests/test_models.py`. These belong to Antigravity and were left untouched.
To obtain a completely green repository-wide lint run, Antigravity must address
those two files; rerunning a data download will not correct style violations.
After those edits, rerun, in order:

```sh
.venv/bin/python3 -m pytest -q tests/test_models.py
.venv/bin/python3 -m pytest -q tests/data/test_fyers_sample.py tests/data/test_captured_fyers.py
.venv/bin/ruff check .
```

The offline preflight checks the existing captured evidence and local behavior.
It does not reauthenticate, spend expired-history allowance, prove today's live
API availability, or establish full advertised history coverage.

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

For local downloads, choose a cache root such as
`data/data_cache/fyers` (ignored by the existing `.gitignore`). Pass a
`FyersClient(client_id, access_token, expired_budget=10)` and a `CacheStore(root)`
to `HistoricalDownloader`. No credentials are needed for any tests. No live
download or bulk job was part of the offline validation.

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

Historical lot/tick archives and a dated exchange calendar still need to be
supplied from verified sources before a real backtest. The loaders require explicit
historical records. Download chunks must stay within independently verified provider coverage;
the existing 30-minute T3 sample is the only coverage evidence in this repository.
