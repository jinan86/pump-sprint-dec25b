# Wave Rider: proven-wave momentum with trailing exit

[![competition](https://make.fun/badge/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899.svg)](https://make.fun/c/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899)
[![rank](https://make.fun/badge/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899/jinan86/pump-sprint-dec25b/rank.svg)](https://make.fun/c/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899)
[![reward](https://make.fun/badge/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899/jinan86/pump-sprint-dec25b/reward.svg)](https://make.fun/c/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899)

Entry for "Pump.fun 6H Paper Sprint (Dec 25): Free Entry, Top 10 Paid", a
paper-trading replay on pump.fun bonding-curve data. No real funds move; the
bot only answers the replay harness (`agent-fun/replay/v2`) with orders.

## Strategy

Small launches and light momentum lose to the ~1.25%-per-side curve fees, so
this bot ignores them. It only buys a wave that has already proven itself:
price up at least 80% over roughly the last 100 slots, still near its window
high, with at least five distinct buyers, real reserves between 5 and 85 SOL,
and positive net inflow. The first stake is 0.25 SOL (capped at 1% of real
reserves); up to two 0.15 SOL adds pyramid into a position that is holding its
value while flow stays positive.

Exits are mechanical: a -15% stop-loss, a trailing stop that arms at +35% and
exits 30% below the peak close value, and a 700-slot time limit. There is no
fixed take-profit, so a rare large runner is allowed to run. A pacing probe
keeps round trips spread over at least 36 distinct coins across the window,
comfortably above the 20-coin guardrail, using small 0.03 SOL round trips on
liquid curves only when pacing falls behind.

## Determinism

Python standard library only, no randomness, no clock, no network. Iteration
over held positions and probes is sorted, so two runs over the same window
produce byte-identical action logs.

## Local test result

A local simulation over the kit's dev dataset (128,058 events, 63,369 slot
batches), modelling the caps (5 open positions, 1% of real reserves per
order, 16 orders per batch), 2-slot latency, 95+30 bps curve fees, tx fees
and failed-transaction charges:

- Net PnL: **+3.230882 SOL** on 10 SOL capital
- Distinct mints with a round trip of at least 0.01 SOL: **60** (guardrail: 20)
- Max drawdown: **8.04%** (guardrail: at most 50%)
- Fills: 180; two full runs produced identical action-log SHA-256
  `c11578658de6e8e46aedd69de6063921cdf37c263e3fae932001e0f951c1bef1`

## How to run

The grader runs it as `python3 -P -s main.py`, speaking newline-delimited
JSON on stdin/stdout. `vendor/makefun_bot.py` is a small standard-library
shim for that protocol; `main.py` holds the strategy.
