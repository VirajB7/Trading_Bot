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

- [ ] **T11 — Fixed-INR lot exits:** At +₹3,000 sell one lot of both legs and keep the other on the original strike and expiry. Measure +₹1,000 / −₹500 from the partial fill. At −₹1,000 close both lots and wait for a fresh eligible signal. Verify net costs, order sizes, re-entry limits and end-of-day liquidation.

  **Guided implementation order** in [strategy/v2.py](strategy/v2.py)

  1. Fill in `fixed_limits_v2`. The two-lot target stays at ₹3,000 when the stop changes to ₹1,000.
  2. Fill in `evaluate_v2_exit`. Keep the original Basket 1 identity while one lot remains.
  3. Run `.venv/bin/python3 -m pytest -q tests/strategy -k v2`.

  **Proposed re-entry assumption** — Keep the ₹1,500 daily cap. After a two-lot stop, require the existing fresh Basket 2 signal after 15 minutes and before 14:00. Buy one new ATM lot with ₹500 risk and ₹1,000 target only if settled losses leave enough budget. A fill at −₹1,000.01 leaves ₹499.99 and blocks that trade. End entries for the day after the profit target. Leave percentage mode on v1.

  **Antigravity handoff** — Keep v2 disabled in the replay CLI and broker until the following changes are tested together.

  - In `models.py`, preserve the original position and partial sale alongside the remaining one-lot position. Proposed contract additions follow.

  ```diff
   @dataclass(frozen=True)
  +class PartialExit:
  +    original: OpenBasketPosition
  +    decision_time: datetime
  +    fill: BasketFill
  +    realized_pnl_inr: Decimal
  +    runner_baseline_inr: Decimal
  +
  +
  +@dataclass(frozen=True)
   class ClosedBasketResult:
  @@
       invalidation_reason: str | None = None
  +    partial_exit: PartialExit | None = None
  @@
   class DailySessionState:
  @@
       realized_pnl_inr: Decimal = ZERO
  +    partial_exit: PartialExit | None = None
  ```

  - In risk and replay, latch the first ₹3,000 mark once. Pass that event to the v2 exit evaluator before building a full-size order. Preserve hard daily and account shutdowns, missing-data invalidation and the 14:59 full exit. If the partial sale is pending at the 14:59 decision, schedule the remaining lot for 15:00. Keep the one-minute delay.
  - In execution, allow a one-lot reduction only on the initial two-lot target. Verify **both** original live holdings before selling. Reconcile one lot per leg, halt and flatten on mismatch. After a successful reduction, allocate half of each original buy fill and its charges to each lot. Credit actual net sale proceeds once. Keep the remaining entry basis, contracts, timestamps and basket count. Set the baseline to the retained lot's net liquidation P&L at the split using the sale prices and applicable costs. Never place a replacement buy.
  - Mark daily P&L as the realized sale plus the remaining lot's full net mark. Use the change from baseline only for the retained lot's stop and target. With a ₹3,000 combined split mark, the two thresholds correspond to approximately ₹2,500 and ₹4,000 before fill differences. Only final settlement starts cooldown. Record one basket with both sales, six leg-order fees and slippage counted once. Verify cash, daily P&L and report equity agree, including when later marks are missing.
