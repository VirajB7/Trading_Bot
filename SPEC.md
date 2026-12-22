# SPEC: Intraday ATM Long Straddle With One Smaller Re-entry

## 1. Strategy and contract selection

Trade **NIFTY index options**, buying both legs together:

| Entry | ATM call | ATM put |
|---|---:|---:|
| First basket | 2 lots | 2 lots |
| Second basket, optional | 1 lot | 1 lot |

- Both legs must have the **same strike and expiry**.
- ATM is the listed strike nearest NIFTY spot at signal time; ties select the lower strike.
- Choose the nearest expiry with at least two trading sessions remaining after today, including expiry day.
- Read historical lot sizes, expiries, and tick sizes from date-effective contract metadata.
- Freeze contracts after entry. Recalculate ATM for the second basket.
- Never sell options to open, adjust individual legs, average down, or hold overnight.
- Starting capital is a required backtest input. Skip baskets whose full premium and charges exceed available cash.

This strategy tests whether rapid price expansion can overcome the cost of buying both options. A directional trend alone does not establish a profitable straddle.

## 2. Exact entry conditions

Use NIFTY spot five-minute candles and `Asia/Kolkata` time. Evaluate only completed candles.

Calculate EMA20, EMA50, ATR14, and ADX14. Use standard Wilder smoothing for ATR/ADX, SMA-seeded EMAs with `α = 2/(n+1)`, and 250 completed candles of warmup. Carry indicators across regular sessions without synthetic overnight bars.

Freeze the opening range from **09:15–09:30**:

- `ORH = maximum high`
- `ORL = minimum low`

### First basket

Look for entry between **09:35 and 11:00**, inclusive.

Require:

- `ADX14[t] ≥ 20`.
- Signal candle true range `≥ 1.25 × ATR14[t−1]`.
- One of the following directional setups:

| Condition | Bullish expansion | Bearish expansion |
|---|---|---|
| Breakout | `Close[t−1] ≤ U < Close[t]` | `Close[t−1] ≥ D > Close[t]` |
| Trend | `Close[t] > EMA20[t] > EMA50[t]` | `Close[t] < EMA20[t] < EMA50[t]` |
| EMA slope | `EMA20[t] > EMA20[t−3]` | `EMA20[t] < EMA20[t−3]` |

Where `U = ORH + 0.10 × ATR14[t]` and `D = ORL − 0.10 × ATR14[t]`.

**Both setups buy the complete ATM CE+PE basket.**

### Second basket

Consider a second basket only after the first is fully closed, after a **15-minute cooldown**, and before **14:00**.

Require all of:

- No daily loss, protected-profit, or account drawdown shutdown.
- `ADX14[t] ≥ 25` and `ADX14[t] > ADX14[t−3]`.
- `ATR14[t] > ATR14[t−3]`.
- `abs(EMA20[t]−EMA50[t]) ≥ 0.5 × ATR14[t]`.
- Either bullish EMA alignment/slope and a close above the preceding 12 candles’ highest high, or mirrored bearish conditions below their lowest low.
- The basket’s planned net loss fits within the remaining daily risk budget.

The first basket may have closed profitably or at a loss. A full daily stop ends trading immediately, so re-entry after a loss requires remaining loss allowance.

Maximum **two completed baskets per day**.

## 3. Stops, targets, and profit protection

### Configuration

```text
risk_mode = fixed_inr | premium_pct

# Default fixed-rupee mode
first_basket_risk_inr = 1500
second_basket_risk_inr = 750
reward_multiple = 2

# Alternative percentage mode
basket_stop_pct = 0.10
basket_target_pct = 0.20

# Daily controls, active in both modes
daily_loss_limit_inr = 1500
daily_profit_target_inr = 3000
post_target_profit_floor_inr = 1500
allow_second_after_target = true

max_baskets_per_day = 2
square_off_trigger_time = 14:59
square_off_time = 15:00
max_account_drawdown_pct = 0.25
```

The smaller fixed stop for basket two scales planned risk with its halved lot count.

### Basket P&L and exits

For per-leg quantity `Q`, entry premiums `CE₀, PE₀`, and liquidation prices `CEₜ, PEₜ`:

`BasketNetPnL = Q × [(CEₜ−CE₀) + (PEₜ−PE₀)] − all entry and estimated exit costs`

Costs include brokerage, taxes, and modeled slippage, counted once.

- **Fixed mode:** Exit at net basket P&L `≤ −R` or `≥ 2R`.
- **Percentage mode:** Let `B = Q × (CE₀+PE₀)`. Exit at net P&L `≤ −0.10B` or `≥ 0.20B`.
- For either basket, keep both legs open until a stop, target, or existing risk control triggers. Elapsed holding time alone never triggers an exit. Close any remaining position in full at 15:00 IST.
- Close both legs together; no individual-leg stops or profit-taking.

Daily P&L includes realized results and the open basket’s estimated net liquidation P&L.

### Daily state rules

1. **Daily P&L ≤ −₹1,500:** Close both legs and lock trading until the next session.
2. **Daily P&L first reaches +₹3,000:** Close both legs and latch `daily_target_hit`.
3. After that target event, permit the unused second basket only if its full planned net risk fits above the **₹1,500 protected-profit floor**.
4. Once re-entered after the target, use the second basket’s own `2R` target. Do not repeatedly trigger the already-consumed ₹3,000 daily target.
5. If daily P&L subsequently reaches ₹1,500 or lower, flatten and lock the session.
6. A 25% fall from account equity’s running high-water mark triggers flattening and a persistent shutdown requiring operator reset.

Example under modeled fills: first basket earns ₹3,000; the second risks ₹750 to target ₹1,500. Planned final outcomes are **₹2,250 or ₹4,500 net**.

**The profit floor is an exit rule, not a guarantee:** gaps, failed exits, and slippage can breach it. The planned basket R:R is 1:2; time exits and portfolio limits can shorten realized rewards.

In percentage mode, skip entries whose calculated risk exceeds available daily allowance. Do not silently tighten their percentage stop.

### Strategy v2 exception (fixed INR, opt-in)

The v1 rules above remain the CLI defaults. For v2, measure the ₹1,000
two-lot stop, ₹500 single-lot stop and ₹1,500 daily loss limit in raw
premium P&L. Multiply the change in the combined CE and PE reference
prices by quantity per leg. Measure a retained lot’s stop from the
partial fill. Measure daily loss from each basket’s original entry and
combine settled sales with the open quantity. A fresh one-lot Basket 2
needs ₹500 of remaining raw daily budget after the first basket settles.

The first +₹3,000 net target sells one lot on both legs and disables
further entries. The runner targets a +₹1,000 net change from the split.
A fresh Basket 2 targets +₹1,000 net. Keep the floor on net daily P&L and
measure drawdown on net account equity. Preserve the one-minute delay and adverse
fills from §4. For v2 backtests only, the default ₹150 round-trip charge
replaces the itemized fees for a complete basket of either size, even with
two sales. Report fees and slippage once in net results.

## 4. Free API, data, and execution assumptions

### Broker/data source: FYERS Standard

Use FYERS Standard without a paid upgrade. FYERS states its Standard API has no additional subscription fee and documents expired F&O history, with **10 expired-contract intraday requests per day**. Standard active-instrument intraday history is limited to one year; expired-contract history extends to two years. Use the verified overlap. [Standard access](https://fyers.in/community/t/more-data-higher-api-limits-with-fyers-prime/24949), [data limits](https://support.fyers.in/portal/en/kb/articles/what-are-the-fyers-api-rate-limits-for-standard-and-prime-plans)

Implementation starts with an authenticated sample download covering NIFTY spot and one expired ATM CE/PE pair. Verify coverage and timestamp semantics before bulk downloading.

- Load spot and fixed-contract option **one-minute OHLCV**; OI is optional.
- Cache raw responses and normalized data.
- Group requests by contract/date range, checkpoint downloads, and resume within quota.
- Preserve the actual selected strike throughout each basket. Never substitute a rolling ATM series after entry.
- No paid fallback without a changed requirement.

### Basket execution

Represent each entry and exit as one two-leg basket. Prefer FYERS’ native `place_multileg_order` API: two legs, limit prices, IOC validity, and matching stream identifiers. Its documentation distinguishes this from sequential basket submissions. [Multi-leg API](https://fyers.in/api-docs/v3/api/trading/order-placement/sync/multi-leg-order/)

Antigravity must reconcile actual fills. Any incomplete or mismatched entry triggers cancellation, flattening of residual exposure, and session shutdown.

### Initial backtest execution model

- Signals use completed five-minute spot candles.
- Monitor combined option P&L at synchronized one-minute closes.
- Fill decisions at the following minute’s open, with a one-minute delay.
- Initiate scheduled square-off at 14:59 for modeled execution at 15:00.
- Apply adverse slippage per leg per fill: `max(one tick, 0.25% of premium)`; stress-test twice that allowance.
- Missing leg prices invalidate the affected basket result; never forward-fill.
- Never add independently observed CE and PE highs/lows to infer a basket target.

Charge **₹20 per executed leg order** under the Standard pricing assumption: ordinarily ₹80 brokerage for a complete straddle round trip, before taxes. Add date-effective STT, exchange charges, GST, stamp duty, SEBI fees, and other applicable levies. [FYERS pricing](https://fyers.in/pricing), [per-leg brokerage](https://support.fyers.in/portal/en/kb/articles/what-is-a-multi-leg-order-and-how-is-it-different-from-the-multi-order-api-bracket-order)

Candle backtests provide preliminary estimates; historical candles do not establish executable bid/ask fills or intraminute profit-floor protection.

## 5. Implementation handoff and validation

**Antigravity**

- Define shared candle, contract, basket-intent, fill, position, configuration, and daily-state types in `models.py`.
- Basket intents carry two contract IDs, equal per-leg lot counts, entry reason, and decision timestamp.
- Own risk enforcement, fill reconciliation, fee accounting, daily target/floor latches, execution, and replay ordering.

**Codex**

- **`strategy/`:** Indicators, expansion/trend signals, ATM/expiry selection, basket intents, cooldowns, and pure exit-condition evaluation.
- **`data/`:** FYERS historical adapters, resumable caching, metadata normalization, synchronized option series, aggregation, and quality reports.
- **`tests/`:** Indicator fixtures, both trend directions, fixed-strike holding, exact lot counts, re-entry eligibility, cost accounting, missing data, and no-lookahead checks.

**Acceptance**

- Replay the longest verified common history available; reserve the final 25% chronologically as untouched evaluation data.
- Compare fixed and percentage modes using identical entry rules and dates.
- Report net expectancy, win rate, profit factor, drawdown, skipped entries, profit-floor breaches, and results with/without second entries.
- Test first full-stop shutdown, ₹3,000 target consumption, guarded re-entry, ₹1,500 floor shutdown, and forced end-of-day exits.
- Confirm insufficient cash or risk allowance causes rejection without changing requested lot counts.

**Top three backtest failure modes**

1. **Theta/IV effects:** A visible trend produces insufficient combined premium appreciation.
2. **Data artifacts:** Rolling ATM substitution, unsynchronized legs, or incorrect historical contract sizes manufacture profits.
3. **Execution optimism:** Four fills per basket, spreads, latency, and failed exits erase returns or breach daily limits.
