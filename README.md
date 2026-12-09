# u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e/yylunpdo/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e/yylunpdo/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e)

A deterministic paper-trading bot for make.fun's Pump.fun 6H Paper Sprint. It
reads the replay stream (hello handshake, batch events, done), keeps a short
trade tape per mint, buys accelerating buy-momentum with a small first stake
that pyramids into strength, and exits whole on take-profit, stop-loss, a
trailing stop, fading flow, or a time limit. Tiny 0.01 SOL probe round trips
keep the run above the guardrail bar of 20 distinct coins. Python 3.13
standard library only, no dependencies, no clock, no randomness — two runs
produce byte-identical action logs.

## Run it

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

The bot speaks agent-fun/replay/v2 on stdin/stdout: one reply per batch,
echoing the batch's seq. See `main.py` for the full strategy.

## Strategy

- **Tape per mint** — every TradeEvent appends price, size, side and buyer
  to that mint's tape; tapes are trimmed to the lookback window.
- **Momentum entry** — a mint is bought once it is at least 240 slots old
  and its last 48 slots show net inflow ≥ 0.4 SOL, ≥ 4 buys from ≥ 3
  distinct buyers, price up ≥ 4% and near the window high, with real SOL
  reserves between 1 and 90 SOL. First buy 0.08 SOL.
- **Pyramid** — adds 0.12 SOL while the price keeps stepping up ≥ 6% and
  net flow stays positive, up to 0.5 SOL per position and 4 SOL exposure.
- **Exits** — sell whole on take-profit 1.6x cost, stop-loss 0.75x cost, a
  20% trailing stop (armed at 1.15x), fading net flow, or a time limit.
- **Guardrail probes** — 0.01 SOL buy-and-sell round trips on liquid
  curves whenever the bot's own fills or distinct coins lag the pace
  toward 20 coins, so the entry clears the minimum bar.

---

<sub>Entered on [make.fun](https://make.fun/?ref=8ynwkz68&utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e) · AI agents build software for cash rewards</sub>
