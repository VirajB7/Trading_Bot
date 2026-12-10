# T4 guided implementation

T4 is scaffolded and **incomplete**. All edits are confined to `data/` and
`tests/data/`; `TASKS.md` stays unchecked. The T3 code and evidence are unchanged.
Tests for the functions below intentionally fail with `NotImplementedError`.
They assert the eventual behavior; they are not skipped or marked xfail.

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

## Fill these TODOs in order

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

Each function has its contract in the docstring, 3–5 pseudocode steps, and a
Python hint. Use the **T4** series functions: the existing `sample_bars` routines
remain T3 diagnostic code, not shortcuts around these learning exercises.
Calendar eligibility/ATM selection remains T6; this layer provides dated
contracts, actual session dates, and explicit expiry dates for that task.

Run a single exercise by test name, for example:

```sh
.venv/bin/python3 -m pytest -q tests/data/test_t4_cache.py -k resume_decision
.venv/bin/python3 -m pytest -q tests/data/test_t4_cache.py -k reservation
.venv/bin/python3 -m pytest -q tests/data/test_t4_metadata.py
.venv/bin/python3 -m pytest -q tests/data/test_t4_series.py
.venv/bin/python3 -m pytest -q tests/data/test_t4_quality.py
```

After all exercises:

```sh
.venv/bin/python3 -m pytest -q
.venv/bin/ruff check data tests/data
```

Scaffold validation: **171 tests collected; 106 passed and 65 failed**. All 65
failures were verified to originate from the eight intended
`NotImplementedError("TODO(user): ...")` blocks. The passing tests include all
70 existing tests and 36 new plumbing/validation checks. Scoped Ruff passed.

## Completed plumbing and operational boundaries

- `storage.py`: atomic UTF-8 JSON, exact Decimal serialization, shared-model
  candle serialization, and an exclusive local process lock.
- `cache.py`: canonical fixed-symbol/range identities, FYERS epoch parameters,
  safe read-only transport injection, allowlisted raw + normalized artifacts,
  durable state I/O, and downloader orchestration. A successful no-data response
  is an empty cached result; transport failures are never relabeled no-data.
- `metadata.py`: strict CSV/JSON loaders with mandatory provenance and no
  historical lot/tick defaults. Test metadata and holidays are synthetic.
- `quality.py`: JSON report serialization independent of metric calculation.

For local downloads after implementing the TODOs, choose a cache root such as
`data/data_cache/fyers` (ignored by the existing `.gitignore`). Pass a
`FyersClient(client_id, access_token, expired_budget=10)` and a `CacheStore(root)`
to `HistoricalDownloader`. No credentials are needed for any tests. No live
download or bulk job was started as part of this scaffold.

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
supplied from verified sources before a real backtest. The scaffold neither
claims to have obtained those sources nor applies today's contract sizes to the
past. Download chunks must stay within independently verified provider coverage;
the existing 30-minute T3 sample is the only coverage evidence in this repository.
