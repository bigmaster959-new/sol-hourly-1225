# Slow Tide: Hourly SOL/USDC Paper Trading

[![make.fun bounty](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc) [![rank](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc/bigmaster959-new/sol-hourly-1225/rank.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc) [![reward](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc/bigmaster959-new/sol-hourly-1225/reward.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc)

A deterministic hourly paper-trading bot (`main.py`, pure standard library) speaking agent-fun/bars-replay/v1 directly. It follows only trends that have had time to prove themselves: each symbol is scored on a long 21-hour drift normalised by its own 18-hour realised volatility, cross-checked against a slow 9-vs-27 hour EMA gap. Position size shrinks as volatility grows and never exceeds 17% of equity in one name (book cap 92%), with breadth throttling, a 12% stop-loss, a 9% trailing giveback exit, drawdown brakes, and a small activity floor so the trade-count guardrail is met even in a flat market.

Referral code: 3y5654gr
