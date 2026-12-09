# T3 authenticated verification

Captured **10 December 2026, 00:15:16 IST** using the existing FYERS app and
authenticated read-only historical endpoints. No orders or subscription changes
were made. The OAuth exchange succeeded; the returned token was saved only in
ignored `.env` and is absent from captured fixtures and reports.

## Observed sample

| Field | Actual result |
| --- | --- |
| Spot symbol | `NSE:NIFTY50-INDEX` |
| CE symbol | `NSE:NIFTY26D0125750CE` |
| PE symbol | `NSE:NIFTY26D0125750PE` |
| Expiry, checked against both discovery responses | 1 December 2026 |
| ATM reference | Spot close 25,740.35 at 09:16 on 25 November 2026 |
| Selected common strike | 25,750 |
| Verified common window | 25 November 2026, **[09:15, 09:45) IST** |
| 1m bars | 30 each for spot, CE and PE; zero missing minutes |
| Native 5m bars | Six each for spot, CE and PE |
| Expired-history requests in the successful run | Four |

**1m and 5m timestamps are supported as bar-open labels for all three sampled
series.** Each starts at 09:15. Each of the six broker 5m bars exactly matches
the open, maximum high, minimum low, last close and summed volume of its five
corresponding 1m bars. There were zero mismatches or incomplete groups. Epoch
`1795578300` maps to `2026-11-25T09:15:00+05:30` in `Asia/Kolkata`.
Normalized records use existing `models.Candle` and
`models.SynchronizedMinuteBar`; missing inputs remain `None`.

This verifies the sampled window, **not the entire advertised one-year spot /
two-year expired-F&O history range**. A single historical option pair also cannot
establish continuous coverage across past expiries. Boundaries and missing
history across the broader dataset remain unverified.

## Symbol and metadata findings

The exact successful expired symbols are copied from API discovery. The observed
weekly encoding is `NSE:NIFTY` + `26D01` + `25750` + `CE`/`PE` for this expiry;
the `D` represents December. This does not establish a universal symbol format
for monthly expiries or other dates. Discovery returned 564 option symbols.

The responses expose the expiry date, contract symbols and OHLCV; option candles
also expose named `open_interest`. The spot response uses six fixed core fields;
expired responses include `columns` and `schema_version`.

**Historical lot size, tick size and effective dates were not returned in the
queried responses.** No current metadata was substituted, no tick size was
inferred from price differences, and no incomplete `OptionContract` was created.
T4 must source date-effective contract specifications before position sizing or
a full historical backtest. No `models.py` change is needed for T3.

## Execution and evidence

The first post-exchange run stopped on HTTP 429. The successful run used request
spacing of at least 1.25 seconds. The client still stops on 429 without automatic
retries and exposes only safe operation/code/Retry-After diagnostics. Persistent
account-wide quotas and resumable bulk downloads remain T4.

- Actual sanitized fixture: `tests/data/fixtures/fyers_20261125.json`.
- Explicitly synthetic edge-case fixture: `tests/data/fixtures/synthetic_sample.json`.
- Full local sanitized capture, ignored by Git: `data/sample.json`.
- The committed capture trims the discovery list to the matched pair and records
  that reduction in its provenance. OHLCV values and timestamps are preserved;
  Decimal values are serialized as exact strings. Credential-value scanning
  passed before saving the fixture.

Validation: **70 tests passed** (`.venv/bin/python3 -m pytest -q`), and scoped
Ruff checks passed (`.venv/bin/ruff check data tests/data`).

T3 ends here. T4 has not started.
