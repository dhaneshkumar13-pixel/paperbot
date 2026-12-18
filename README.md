# NIFTY option-selling PAPER bot: seven strategies (A–G), free cloud setup

**This is a paper bot. It places no orders.** There is no order code anywhere in this repository.
Its only Breeze calls are read-only: quotes, the live price feed, 1-minute history and the margin calculator.

## The seven strategies (rules frozen 18 Dec 2026, copied from the backtest)
| | Rule | Trades on |
|---|---|---|
| A | Sell ATM straddle 09:20, buy 800-pt hedges; 25% stop on each side; exit 15:25 | expiry day |
| B | Iron fly 13:45: sell ATM straddle, buy 300-pt wings; stop when the fly costs 1.75× the credit; else held to settlement | expiry day |
| C | Sell ATM straddle 09:16, buy 800-pt hedges; stop when both shorts together are up 35%; exit 15:25 | expiry day |
| D | Skew: put 200 below vs call 200 above, against its own last 20 days; first z beyond ±1.5 (10:00–14:45) → sell the rich side's ATM credit spread, 300-pt wing, stop at 1.75× credit, exit 15:25 or settlement | 0–2 days before expiry |
| E | Sell 1% OTM strangle at 09:30 two sessions before expiry, buy 800-pt hedges, exit expiry day 15:10 | 2 days before |
| F | Sell ATM straddle at 09:30 two sessions before expiry, buy 800-pt hedges, 100% combined stop, exit expiry day 15:10 | 2 days before |
| G | Sell ATM straddle 15:25 the day before expiry, buy 800-pt hedges, exit expiry day 09:20 | 1 day before |

The engine (`engine7.py`) was checked against the backtest on all 1,906 stored days, 2019–2026.
A, C, E and G matched trade for trade, and F matched 409 of 410. B matched 392 of 405; the differences are
big-move days where the old backtest had squeezed the hedge strike. D matched 1,088 of 1,093.

## Pass / fail (fixed in advance, judged per strategy)
- **Pass:** after the minimum number of trades (12; 20 for D), the average real P&L per trade is above zero.
- **Fail:** cumulative real P&L falls below that strategy's worst backtest drawdown
  (A −23,808 · B −26,885 · C −64,074 · D −63,643 · E −1,18,313 · F −1,90,513 · G −96,056).
- A strategy is never promoted just for leading the table. A and C overlap, so they are not independent results.

## What you get (in `paper/`, readable in the GitHub app)
- `SUMMARY.md`: the scoreboard, with each strategy's trades, wins, model vs real rupees, drawdown and status.
- `trades7.csv`: one line per trade: legs, entry and exit prices, model P&L, real P&L, margin.
- `logs/<date>.txt`: everything the bot did that day, minute by minute.
- `state7.json`: positions carried overnight and the skew history. Do not edit it.

**Model** = the backtest's own fill rule. **Real** = the bid when selling and the ask when buying, at that moment.
If GitHub starts the job late, or the noon hand-over leaves a gap, the missed minutes are rebuilt from Breeze 1-minute history.
Any trade touched by that is marked `gap_filled=1`, and its real fill falls back to the model fill.

## Daily schedule (automatic, IST)
| Time | Step |
|---|---|
| 08:47 | The morning job starts. On days with nothing to do (usually Wednesday and Thursday) it exits in under a minute. |
| 09:16–12:30 | It logs in with your TOTP, watches about 42 NIFTY option prices live, and runs the rules every minute. |
| 12:30 | It saves its state (GitHub's 6-hour job limit). The afternoon job logs in again and continues. |
| 15:30 | It closes the day, writes the results and commits them to `paper/`. |

## GitHub minutes
A full trading day uses about 400 minutes, and A–G trade on roughly 3 days a week, so the bot needs about **5,000 minutes a month**.
A **private** repository gets 2,000 free minutes a month, which would run out mid-month (the bot then simply stops; nothing is charged unless you set a spending limit).
A **public** repository gets unlimited free minutes. Secrets stay hidden even then, but the code and the paper results become visible to anyone.

## Setup (already done for the V6 bot; nothing new is needed)
The same five secrets: `BREEZE_API_KEY`, `BREEZE_API_SECRET`, `BREEZE_USER_ID`, `BREEZE_PASSWORD`, `BREEZE_TOTP_SECRET`.
To test the login: **Actions → paperbot → Run workflow → check**.

The older V6 bot (`paperbot.py`) is kept for reference but no longer scheduled. Strategy A is V6 with an 800-pt hedge.
