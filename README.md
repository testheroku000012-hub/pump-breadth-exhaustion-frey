# Pump Breadth + Exhaustion

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/testheroku000012-hub/pump-breadth-exhaustion-frey/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/testheroku000012-hub/pump-breadth-exhaustion-frey/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)

A deterministic Python bot for the Pump.fun 6H Paper Sprint (Dec 14) replay on make.fun, built on the vendored `agent-fun/replay/v2` Python shim (`vendor/makefun_bot.py`). It runs as `python3 -P -s main.py` and reads no clock, environment, or randomness, so two runs over the same replay produce identical orders.

## Strategy: unique-buyer breadth + sell-pressure exhaustion

Most bonding-curve coins that pump are carried by one or two wallets and die when they exit. This bot instead looks for coins being re-accumulated broadly after a dip, once sellers are exhausted:

- **Entry** — only coins whose `CreateEvent` was seen, with 3–80 SOL of real quote reserves, age ≤ 4,000 slots, at least 15 trades, and a price 8–45% below its peak. Over the last 80 slots it requires at least 10 distinct buyers, buys making up at least 60% of quote flow, sell flow in the second half of the window faded to at most 100% of the first half (exhaustion), and the price back at or above its level from 60 slots ago (reclaim). Candidates are ranked by unique-buyer count, then reserves. Size is 0.5% of real quote reserves, capped at 0.15 SOL, with at most 5 committed positions and 2 entries per mint.
- **Pyramiding** — positions are added to on +30% price steps once the position is up at least 0.95× and reserves stay healthy (at least 2.1 SOL), sized at 1% of real quote reserves (capped by the remaining position cap and 50% of free cash), up to 1.0 SOL total cost per mint.
- **Exits** — a 0.78× stop, a trailing exit after a 1.35× peak gives back 22%, a reserve-collapse exit, a stall exit and a 900-slot time exit (both below 1.6×) for positions that go nowhere, and tranche harvests (45% at 1.6×, repeatable; 50% at 2.8×).
- **Risk pause** — if approximate equity (cash plus positions marked at 98.75% of curve price) falls 35% below its peak, no new entries or adds are placed until it recovers.
- **Cooldowns** — at least 4 slots between orders on a mint, and a 600-slot re-entry cooldown after a position fully closes.

## Layout

- `main.py` — the strategy.
- `vendor/makefun_bot.py` — the make.fun replay bot shim, vendored unmodified.
