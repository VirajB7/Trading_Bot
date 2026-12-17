# T3: FYERS Standard sample

T3's authenticated sample was **verified on 10 December 2026**. See
[T3_VERIFICATION.md](T3_VERIFICATION.md) for observed facts and limits. The tests
include both explicitly synthetic protocol data and a sanitized actual FYERS
capture at `tests/data/fixtures/fyers_20261125.json`. Full historical coverage and
historically sourced lot/tick records still need to be supplied to T4.

## Run

The process needs `FYERS_CLIENT_ID` (dashboard **App ID**, not customer login ID)
and `FYERS_ACCESS_TOKEN`. Supply them locally through environment variables.
The downloader does not need the App Secret and does not perform browser login.
A non-trading FYERS app with historical-data permission is sufficient. No
orders, profile queries, or subscription changes are made.

From the repository root, with credentials already exported:

```sh
.venv/bin/python3 -m data.fyers_sample \
  --sample-date 2026-11-25 --expiry-date 2026-12-01 \
  --minutes 30 --output data/sample.json
```

These dates were verified in the T3 capture. For another run, choose a trading session
before a listed expiry that has already expired, within your Standard plan's
history allowance. Discovery must confirm the requested expiry. The default
window is 09:15–09:45 IST; `--minutes` accepts 10–60 in multiples of five.

The sample uses the first completed spot minute's close to choose the nearest
common CE/PE strike, breaking ties downward. This is sample selection, not the
T6 trading signal or expiry/calendar implementation. The contracts are frozen
for this download. Full-strategy expiry-session eligibility belongs to T4/T6.

Each successful run makes eight read-only requests: spot 1m/5m, expiry and
contract discovery, and option 1m/5m for each leg. Four calls consume the
expired-intraday allowance. `--expired-budget` defaults to four and may be reduced
to the remaining allowance (0–10). A lower budget can stop the run mid-sample.
This per-run cap cannot track requests from previous runs or other applications;
respect the account-wide ten-per-day limit. There are no automatic retries,
quota bypasses, bulk downloads, or persistent quota/cache machinery (T4).
Requests are spaced at least 1.25 seconds apart within a run, below Standard's
5-per-second and 50-per-minute ceilings. HTTP errors report only the operation,
numeric provider code, and numeric Retry-After when supplied. After HTTP 429 the
client refuses further calls for that run; it never retries automatically.

The standard-library HTTP client uses the data paths in installed FYERS SDK
3.3.0. It avoids that SDK's automatic log-file creation and parses JSON prices
directly into `Decimal`. Redirects are rejected so authorization cannot be
forwarded to another destination. Requests identify the application with an
explicit User-Agent: FYERS' edge rejected urllib's default signature with HTTP
403 during the credential check, while the application signature reached FYERS
and returned HTTP 401 for the supplied credentials. That checks transport only;
it does not verify history access. Error responses are not logged or saved.

## Output and evidence

`data/sample.json` holds allowlisted responses, a verification report, and
serialized shared-model snapshots. It contains public market data and selected
instrument metadata, without credentials, request headers, broker messages, or
account IDs. Output paths must resolve inside `data/`.

- `Candle.timestamp` retains the source label and uses `Asia/Kolkata`.
  The model's bar-open assumption remains provisional until verification passes.
  At least two complete broker 5m candles must exactly match five same-label 1m
  candles' OHLCV, anchored at the 09:15 opening label, for **each** instrument.
  A shifted label, discrepancy, or insufficient evidence is inconclusive; the
  downloader never shifts timestamps merely to force a match.
- `SynchronizedMinuteBar` includes every requested minute. A missing spot, CE,
  or PE candle is `None`, including minutes with all three absent. It never
  fills prices or synthesizes `Candle` instances for absent bars.
- Coverage includes per-series observed bounds, missing minutes, and the exact
  count/first/last of complete common minutes. First/last are not a claim that
  every intervening minute exists. A short sample cannot verify the broker's
  full one-/two-year advertised history windows.
- Symbols are copied from successful expired-contract discovery and validated
  as a same-strike/expiry-code pair. Weekly and monthly encodings are accepted;
  no contract is fabricated from a date or current symbol master.
- Expiry is cross-checked between expiry and contract discovery. Lot/tick and
  effective-date fields are reported if returned. They remain historically
  unverified until backed by date-effective evidence; no current lot/tick
  defaults are inserted and no incomplete `OptionContract` is constructed.

Exit code zero means the authenticated sample has complete common minutes and
timestamp evidence for all three instruments. Exit code two means missing
credentials, rejected requests, invalid data, or inconclusive timestamp evidence.
An inconclusive completed download is saved for diagnosis; a failed request is
not relabeled as an empty successful sample. Metadata absence is an explicitly
reportable T3 finding, not permission to assume historical values.

The verified response subset is saved in `tests/data/fixtures/` with capture
provenance and regression assertions for observed facts. Its discovery list is
trimmed to the chosen CE/PE symbols; the full list had 564 option symbols. The
local `data/sample.json` retains the complete sanitized download and shared-model
snapshots but is ignored by Git to avoid duplicating fixtures on every run.
The separate [T4 data pipeline guide](T4_GUIDE.md) covers the resumable
downloader, historical metadata, series alignment, aggregation, and reporting.

## Offline checks

```sh
.venv/bin/python3 -m pytest -q
.venv/bin/ruff check data tests/data
```

Provider references (documentation, not observed API evidence):

- [Standard plan limits](https://fyers.in/api-docs/v3/getting-started/plans-and-limits/)
- [Historical candles](https://fyers.in/api-docs/v3/api/market-data/historical-data/)
- [Expired F&O candles](https://fyers.in/api-docs/v3/api/market-data/expired-fo-data/get-expired-fo-data/)
- [Contract discovery](https://fyers.in/api-docs/v3/api/market-data/expired-fo-data/get-expired-contracts/)
