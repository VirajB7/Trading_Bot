# NIFTY near-ATM long straddle after a small opening move

**Version 1 · 18 December 2026 · Research only**

This is a separate experiment for a future backtest. The active strategy and its
download plan remain unchanged. The question is whether buying a straddle near
a listed strike after a small move from the open produces positive net returns
without the trend and breakout filters.

## First qualifying entry

Use Asia/Kolkata time and exact decimal prices. Allow **at most one basket per
session**, with no re-entry. Skip the day if no close qualifies.

1. Let `O` be the open of the 09:15 NIFTY spot one-minute candle. This version
   measures movement from the session open, not the previous close or the
   high, low or midpoint of the first 15 minutes.
2. Evaluate completed five-minute NIFTY spot candles in chronological order
   from **09:35 through 11:00 inclusive**. Let `C` be the current close.
   Ignore EMA, ATR, ADX, opening-range breakouts and directional signals.
3. Choose the nearest listed expiry with at least two trading sessions after
   today through expiry inclusive. Let `K` be its listed strike closest to
   `C`, choosing the lower strike on a tie. Use the dated contract metadata.
4. Select the **first close** satisfying both conditions simultaneously.

| Condition | Exact test | Boundary |
| --- | --- | --- |
| Absolute move from the open | `abs(C - O) < O × 0.0025` | Exactly ±0.25% fails |
| Distance from ATM | `abs(C - K) <= 10` | Exactly ±10 points passes |

A prior excursion outside the band does not disqualify a later close.
A single qualifying close suffices. There is no minimum dwell time.

### Examples

Assume an open of 25,400 and listed strikes spaced 50 points apart.

| Spot close | Nearest strike | Decision |
| ---: | ---: | --- |
| 25,390 | 25,400 | Eligible at the lower 10-point boundary |
| 25,410 | 25,400 | Eligible at the upper 10-point boundary |
| 25,420 | 25,400 | Skip, 20 points from ATM |
| 25,430 | 25,450 | Skip, 20 points from ATM |
| 25,500 | 25,500 | Skip, the move from the open exceeds 0.25% |

## Execution and exits

- Buy two lots each of the CE and PE together at the selected strike and
  expiry. Freeze both IDs at the signal. Use the next minute's open for
  execution, so a 09:35 decision fills at 09:36.
- Preserve cash, risk and data checks. If the first signal cannot be filled,
  record why and stop for the day. Never substitute a different strike or a
  later signal based on which prices are cached.
- Monitor combined net liquidation P&L at synchronized one-minute closes.
  Close both legs at **−₹1,500 or below** or **+₹3,000 or above**. Keep
  the daily limits and 25% account drawdown shutdown. Thresholds trigger
  decisions and actual modeled fills can differ.
- Otherwise trigger at **14:59 for a 15:00 IST exit**. No one-hour exit or
  overnight holding. Use `with_three_pm_exit` and `max_baskets_per_day=1`
  when configuring the replay.
- Apply [the project's cost and fill model](../../SPEC.md#4-free-api-data-and-execution-assumptions).
  Count slippage once and repeat at twice the modeled slippage. Flag missing
  data separately from no-signal days. Never forward-fill either leg.

## Baseline for reproducing the scan

The training-only spot scan used the calendar and strike listings available
on 18 December 2026. No option P&L was measured.

| Period | Sessions | First qualifying signals |
| --- | ---: | ---: |
| 26 Dec 2025 – 19 Jan 2026 | 16 | 13 |
| 26 Dec 2025 – 15 Sep 2026, including the first 16 | 178 | 129 (72.47%) |

The ten option downloads available at the time covered none of the required
first-entry pairs. The first 16 sessions required 22 grouped option requests.
Signal frequency says nothing about win rate or profitability.

## Future test

1. Generate a separate request plan from the first signals above. Keep the
   original index intact and share the account quota ledger. Group by exact
   contract in windows of at most 90 days. Never cross the 16 September 2026
   holdout boundary.
2. Start with the 16-session sample and ₹1,00,000 simulated capital to match
   the earlier comparison. Check fills, exclusions, costs and scheduled exits.
3. Compare both strategies over identical training dates and capital. Report
   signal count, fills, missing data, net P&L, expectancy, maximum drawdown
   and double-slippage results. Keep the holdout untouched until the final
   strategy and test procedure are fixed.
