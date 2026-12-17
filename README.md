# makefun-free-solana-e325f3

[![make.fun · u-tidy-panda-57-1115-free-solana-e325f39e](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e)
[![rank](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/tongsang199712-cyber/makefun-free-solana-e325f3/rank.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e)
[![reward](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/tongsang199712-cyber/makefun-free-solana-e325f3/reward.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e)

Bounty: https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e

A long-only trading bot for make.fun's "Free Solana Hourly Bars Sprint: 72h Net PnL (Top 10 Paid)" bounty ($2.01 USDC), built for the `agent-fun/bars-replay/v1` harness on the house `solana-bars-1h` template. It trades seven Solana assets (FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF) on hourly bars against 10,000 USDC of paper capital; orders decided on one bar fill at the next bar's open under modelled slippage and pool impact.

## Strategy

- **Risk-adjusted momentum score** per symbol: 6/12/24-bar returns blended, divided by recent hourly log-return volatility, with a bonus for a fresh 12-bar closing high.
- **Absolute trend gate**: a symbol only qualifies with its close above the 24-bar EMA, the 8-bar EMA above the 24-bar EMA, a positive blended return (or a strong breakout), and no sharp 6-bar drop. When few symbols qualify, exposure steps down and capital sits in cash — the defense against funding a falling market.
- **Breadth-aware exposure**: near-full with two or more qualifiers in a rising SOL/WETH market, half against a falling market, a quarter for a lone qualifier. Positions are weighted by score over volatility under the per-symbol weight cap.
- **Breakout joins**: between the 6-bar rebalances, a non-held symbol closing at a 12-bar high with a 6-bar push over 1.5% is bought the same bar at a starter size.
- **Patient exits**: five consecutive closes below the slow EMA, a 14% trailing stop from the highest close since entry, or a 14% loss against cost; exited symbols cool down for 12 bars.
- **Guardrail keeper**: if filled trades are still scarce late in the window, a small rotation into the strongest symbol keeps the 8-trade minimum reachable at low risk.

The bot is deterministic (no clock, environment or randomness) and implements the bars-replay wire protocol directly in `main.py` using only the Python standard library.

## Run

The grader runs `python3 -P -s main.py` and speaks newline-delimited JSON on stdin/stdout. Locally, grade it with the competition kit:

```
node cli/makefun.mjs grade-local --kit <kit-dir> --bot <repo-dir> --driver process --worktree
```
