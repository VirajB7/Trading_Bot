# AGENTS.md — Dual-Agent Coordination Guide

This repository uses a strict two-agent workflow (**Antigravity** + **Codex in VS Code**) coordinated via `SPEC.md`, `TASKS.md`, `models.py`, and Git commits.

---

## 1. Module Ownership (Never Edit Outside Your Scope)

| Path | Owner | Scope |
| :--- | :--- | :--- |
| `models.py` | **Antigravity** | Shared domain types, enums, invariants, config, state contracts |
| `risk/` | **Antigravity** | Daily P&L latches, profit floor, drawdown shutdown, cost/fee model |
| `execution/` | **Antigravity** | FYERS `place_multileg_order` adapter, paper/backtest broker, fill reconciliation |
| `engine/` | **Antigravity** | Chronological replay ordering, 1m/5m loop orchestration, acceptance metrics |
| `strategy/` | **Codex** | Wilder ATR/ADX, SMA-seeded EMA, ORB, entry signals, ATM/expiry selection, pure exit checks |
| `data/` | **Codex** | FYERS Standard historical fetchers, quota-safe resumable cache, metadata, 1m sync & 5m aggregation, quality report |
| `tests/` | **Both** | Codex owns `tests/strategy/` & `tests/data/` (+ adversarial risk/cost tests); Antigravity owns `tests/models/`, `tests/risk/`, `tests/execution/`, `tests/engine/` |

Rules:
- Read `SPEC.md`, `TASKS.md`, and `models.py` before implementing any task.
- Never modify another agent's owned files to make your code work; if a contract change in `models.py` is needed, propose the exact diff and let Antigravity update `models.py`.
- Always work on one task from `TASKS.md` at a time and update `TASKS.md` when finished.

---

## 2. Technical & Domain Invariants

1. **Language & Tooling:** Python 3.11+ (`python3` in `.venv`), standard library preferred in core domain (`models.py`), `pytest` for tests, `ruff` for linting/formatting.
   - Run tests: `pytest -q` (or `python3 -m unittest` if pytest is not installed yet)
   - Run lint: `ruff check .`
2. **Monetary Precision:**
   - All prices, premiums, cash balances, P&L, charges, slippage, and indicator thresholds use `decimal.Decimal` (never `float` for money or strike tie-breaks).
   - Round order prices to valid contract tick size (`tick_size`, typically `Decimal("0.05")`).
3. **Time & Candle Semantics:**
   - All timestamps must be timezone-aware in `Asia/Kolkata` (`ZoneInfo("Asia/Kolkata")`).
   - `Candle.timestamp` represents **candle open/start time** (verified against FYERS in Task D1). Use `candle.close_time` (`timestamp + interval`) when enforcing completed-candle evaluation.
   - Never fabricate synthetic overnight bars. Never forward-fill missing option candles.
4. **Trading Safety Invariants:**
   - **Buy-to-open only:** Never sell options to open, adjust individual legs, average down, or hold overnight.
   - **Fixed-contract integrity:** Freeze selected `OptionContract` pair upon basket entry. Never substitute rolling ATM strikes after entry.
   - **No double-counted slippage:** `LegFill.reference_price` is raw market price; `LegFill.fill_price` includes adverse slippage (`reference_price +/- slippage_per_unit`). `BasketNetPnL` must count slippage **once**.
   - **No lookahead bias:** Signals at 5-minute close `t` can only use bars with `close_time <= t`. Fills execute at the following 1-minute open (`t + 1m` open).
   - **Secrets:** Never commit `.env`, API tokens, or raw FYERS credentials.

---

## 3. Handoff & Review Protocol

- **Before starting a task:** Check `git status` and read the target task in `TASKS.md`.
- **After completing a task:** Run relevant unit tests, update `TASKS.md` (`[x]`), and commit with a clear message so the other agent can review `git diff` cleanly.
- **Cross-review checkpoints:**
  - Antigravity audits `strategy/` and `data/` diffs for lookahead bias, Wilder/EMA warmup accuracy, ATM tie-breaking, expiry session counting, and missing-data invalidation.
  - Codex writes adversarial edge-case tests against `risk/` and `execution/` mocks (incomplete multi-leg fills, profit-floor breaches, insufficient cash, percentage-mode daily-allowance skips).

---

## 4. Guided Learning Mode (User Writes Core Logic)

Unless the user explicitly says `"implement it fully yourself"`, operate in **Guided Learning Mode** for all new implementation tasks (`T4` onward):

1. **What the agent writes (scaffolding & tests):**
   - Create the target module files, imports, dataclasses/helper types, and function/method signatures with full Python 3.11+ type hints and docstrings.
   - Write the non-core boilerplate: file/cache I/O, JSON/CSV serialization, HTTP/API plumbing, error wrappers, and logging.
   - Write complete unit tests in `tests/` covering happy paths and edge cases from `SPEC.md` (tests should initially fail with `NotImplementedError` on the user-owned functions).
2. **What the user writes (core logic):**
   - Leave core algorithmic, trading, math, synchronization, risk, and state-transition logic unimplemented inside clearly marked blocks:
     ```python
     # TODO(user): <one-line goal> (SPEC.md §<section>)
     # Steps:
     # 1. ...
     # 2. ...
     # Hint (Python): <optional brief syntax/stdlib reminder, e.g. Decimal / bisect / zip>
     raise NotImplementedError("TODO(user): <short label>")
     ```
   - Keep pseudocode concise (3–6 bullet steps) without spoiling the full Python code.
3. **Interactive assist flow:**
   - After creating the scaffold and tests, reply with the ordered list of `# TODO(user):` functions to fill in and stop—wait for the user to write them.
   - When the user says they wrote a function (or asks for help/syntax), run the targeted `pytest` tests, explain any Python syntax issues, type mismatches, or trading edge-case bugs, and let the user fix them (only write the solution if the user explicitly asks).
   - Mark the task `[x]` in `TASKS.md` only after the user's code is in place and all tests for that task pass.
