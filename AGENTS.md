# AGENTS.md — Dual-Agent Coordination Guide

This repository uses a strict two-agent workflow (**Antigravity** + **Codex in VS Code**) coordinated via `SPEC.md`, `TASKS.md`, `models.py`, and Git commits.

---

## 1. Roles & Ownership

| Agent | Role | Responsibilities |
| :--- | :--- | :--- |
| **Antigravity** | **Orchestrator & Lead** | Architecture, task planning, writing task prompts/handoffs for Codex, auditing diffs against `SPEC.md`, reviewing contract/design decisions, and coordinating checkpoints. Does not write implementation code unless explicitly asked by the user. |
| **Codex (VS Code)** | **Developer** | Implements full production code and tests across all modules (`models.py`, `risk/`, `execution/`, `engine/`, `strategy/`, `data/`, `tests/`), runs verification (`pytest`, `ruff`), updates `TASKS.md`, and commits clean, reviewable changes. |

Rules:
- Read `SPEC.md`, `TASKS.md`, and `models.py` before implementing any task.
- Stay scoped to the assigned task in `TASKS.md`; avoid unrelated refactors.
- Codex is authorized to edit all code modules (`models.py`, `risk/`, `execution/`, `engine/`, `strategy/`, `data/`, and `tests/`) for assigned tasks. Clearly summarize any `models.py` contract change in the handoff message and commit for Antigravity's review.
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
- **After completing a task:** Run relevant unit tests and `ruff check`, update `TASKS.md` (`[x]`), and commit with a clear message so Antigravity can review `git diff` cleanly.
- **Review checkpoints (Antigravity):**
  - Audit Codex's diffs across all modified modules against `SPEC.md` and `models.py` invariants.
  - Check `strategy/` and `data/` for lookahead bias, Wilder/EMA warmup accuracy, ATM tie-breaking, expiry session counting, and missing-data invalidation.
  - Check `risk/`, `execution/`, and `engine/` for daily latches, profit-floor breaches, drawdown shutdown, incomplete/mismatched multi-leg fill handling, fee/slippage accounting, cash/allowance rejections without resizing, and replay ordering.
  - Verify adversarial edge-case test coverage (incomplete multi-leg fills, profit-floor breaches, insufficient cash, percentage-mode daily-allowance skips).

---

## 4. Guided Learning Mode (Opt-In Only)

By default, **implement tasks fully** (production code, integration, and tests). Use **Guided Learning Mode only when the user explicitly asks for it** (e.g., `"use guided learning mode"` or `"let me write the core logic"`).

When the user opts in for a task:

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
