# TASKS.md — Implementation Plan & Agent Handoffs

Track progress here. Always complete one task at a time, run tests, and commit before handing off.

---

## Phase 1: Foundation & Contracts
- [x] **T1 (Antigravity):** Create `SPEC.md`, `AGENTS.md`, `TASKS.md`, `pyproject.toml`, `.gitignore`, and package layout.
- [x] **T2 (Antigravity):** Implement shared domain types & invariants in `models.py` + `tests/test_models.py`.

## Phase 2: Data Verification & Strategy Math (Codex)
- [x] **T3 (Codex — `data/`):** Verify FYERS Standard API sample download (NIFTY spot 1m + one expired ATM CE/PE pair). Confirm `Asia/Kolkata` timestamp convention (bar-open vs bar-close), coverage overlap, and contract symbol format before bulk downloads.
- [x] **T4 (Codex — `data/`):** Build resumable, quota-aware cache (`10 expired-contract requests/day`), date-effective contract metadata loader (lot size, tick size, expiry calendar), 1m synchronization (no forward-fill), 5m spot aggregation, and data quality report.
- [x] **T5 (Codex — `strategy/`):** Implement 5m spot indicator calculator (SMA-seeded EMA20/EMA50 with `alpha = 2/(n+1)`, Wilder ATR14/ADX14, 250-candle warmup across sessions without synthetic overnight bars) + fixture tests.
- [x] **Optional dashboard (Codex):** Offline T3–T5 session review and backtest JSON viewer. T9 still owns replay and metrics.
- [x] **T6 (Codex — `strategy/`):** Implement ORB (`09:15–09:30`), ATM strike selection (nearest, tie -> lower strike), expiry selection (>= 2 trading sessions after today including expiry), Basket 1 & Basket 2 entry rules, 15m cooldown, and pure exit-condition checks + no-lookahead tests.

> **Checkpoint A (Antigravity Review):** Audit `data/` and `strategy/` `git diff` against `SPEC.md` (lookahead bias, warmup carryover, fixed-strike preservation, missing-price invalidation).

## Phase 3: Risk, Execution & Replay Engine (Antigravity)
- [x] **T7 (Antigravity — `risk/`):** Implement date-effective FYERS fee/tax calculator (`₹20/executed leg`, STT, exchange, GST, stamp, SEBI), adverse slippage model (`max(1 tick, 0.25%)` + 2x stress mode), cash check, daily P&L / target (`+₹3,000`) / profit-floor (`+₹1,500`) / loss-limit (`-₹1,500`) state machine, and persistent drawdown shutdown.
- [x] **T8 (Antigravity — `execution/`):** Implement simulated 1m-delay backtest executor (and 15:14 trigger -> 15:15 square-off) plus FYERS `place_multileg_order` live/paper adapter with incomplete/mismatched fill cancellation, flatten, and session shutdown.
- [x] **T9 (Antigravity — `engine/`):** Build chronological replay engine combining `data/` -> `strategy/` -> `risk/` -> `execution/`, enforcing chronological 75%/25% split, fixed vs percentage mode comparison, and acceptance report metrics.

- [x] **Checkpoint B (Codex Adversarial Tests):** Verified incomplete and mismatched fills, partial recovery failures, offline FYERS SDK serialization, missing leg candles, guarded re-entry, profit-floor breaches, cash and allowance rejection without resizing, and forced EOD exits. Fixed audit findings #1 (defer the Basket 1 profit floor during exit transit) and #5 (cache 256 replay chunks).

## Phase 4: Preliminary Validation & Acceptance
- [ ] **T10 (Both):** Run in-sample (first 75% chronological) sanity validation, stress-test `2x` slippage, verify acceptance report, then run a single untouched out-of-sample evaluation on the final 25%.

  - [x] Set the default account shutdown to 25% drawdown from peak equity. Keep daily limits unchanged.

  **T10 exit revision — Codex:** Use `strategy.exits.with_three_pm_exit(config)` for both baskets. Tested on the first 16 training sessions. The full replay and holdout remain pending. **Antigravity handoff:** Align the shared defaults in `models.py` and the old deadline expectations in engine/execution tests and docs. The 345-minute span from 09:15 through 15:00 keeps the required positive deadline beyond every eligible holding period.

  ```diff
  -    max_holding_minutes: int = 60
  -    square_off_trigger_time: time = time(15, 14)
  -    square_off_time: time = time(15, 15)
  +    max_holding_minutes: int = 345
  +    square_off_trigger_time: time = time(14, 59)
  +    square_off_time: time = time(15, 0)
  ```

- [x] **T10 research note (Codex):** Saved the [near-ATM straddle experiment](strategy/experiments/near_atm_straddle.md) and reproduced the training spot counts. Option replay remains pending.

## Strategy v2

- [x] **T11 — Fixed-INR lot exits and loss re-entry.** Pass `StrategyV2Config` from
  [strategy/v2.py](strategy/v2.py) to `engine.run_replay` for v2. The default
  `engine.cli`, `StrategyConfig` and percentage mode stay on v1. The v1 rules
  in SPEC §3 apply except for the following v2 changes.

  - Basket 1 opens two lots per leg. At a raw loss of −₹1,000 or below, sell both lots.
    A fresh Basket 2 signal requires the usual 15-minute cooldown from the
    final fill and a decision before 14:00. One lot risks ₹500 to target ₹1,000.
    The ₹1,500 daily cap permits re-entry at a settled −₹1,000 and blocks it
    at −₹1,000.01. Never resize to fit.
  - The first two-lot mark at or above +₹3,000 consumes the daily target.
    Sell one lot of each leg and keep the original pair. Measure the −₹500 stop from raw premiums and
    the +₹1,000 target from net liquidation value at the actual split. No fresh entry follows a target. The ₹1,500 profit floor, daily
    loss cap and account drawdown shutdown remain active. Only the floor is
    deferred during Basket 1 exit transit. A 14:58 target fills at 14:59
    and leaves one lot for 15:00. A first target at 14:59 exits both lots.
  - A successful reduction returns no closed result. `DailySessionState.partial_exit`
    holds the sale while one lot remains. Each lot gets exactly half of the
    original buy debit and charges. Cash receives sale proceeds less sale
    fees once. Equity equals cash plus the remaining debit plus the runner’s
    full net mark. Final settlement moves the sale record to
    `ClosedBasketResult.partial_exit` and books only the runner’s increment.
    One completed basket includes all six leg orders, with slippage already
    in fill prices.
  - **Missing prices in replay.** Invalidate the basket and lock the session.
    Before a sale settles, reverse the whole simulated entry debit. After
    settlement, reverse only the runner’s half debit. Retain the first sale
    and its allocated costs and slippage in cash, realized P&L, the equity
    curve and reported net P&L. Count one invalid basket and exclude it from
    completed trades, expectancy, win rate and profit factor. Never synthesize
    a runner sale. Live mismatches use cancellation, scoped flattening and
    shutdown instead of simulated reversals.

  **Audit coverage.** Synthetic replay and offline broker tests live in
  [test_v2_replay.py](tests/engine/test_v2_replay.py) and
  [test_v2_execution.py](tests/execution/test_v2_execution.py). T10 validation remains separate.

- [x] **T12 — Raw premium loss limits for v2.** Exclude fees and modeled slippage
  from basket stops, the daily loss cap and re-entry allowance. Preserve net profit
  checks, the one-minute delay and adverse fills. Use ₹150 per completed basket
  in the simplified backtest, including split sales.

  - Use the raw reference prices at the delayed entry open and the current
    synchronized CE and PE closes. After a partial exit, the runner stop
    measures movement from the partial sale reference prices. Daily loss
    includes settled and open raw P&L from the original entry. Re-entry
    uses settled raw P&L. Profit targets, floor and equity remain net.
  - Backtests charge ₹75 on entry and ₹75 across all sales, pro rata for
    split sales. Set `backtest_round_trip_inr=None` for itemized charges.
    Paper and live retain itemized costs. The delay changes the reference
    price itself. The separate adverse adjustment remains 0.25% per fill,
    subject to tick rounding. The daily cap can be exceeded after costs
    and price movement between decision and settlement.
