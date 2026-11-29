# DipLadder PaceFlip — @syukuran entry for btc-race-4h-20261129-1500

[![make.fun](https://make.fun/badge/btc-race-4h-20261129-1500.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500)
[![rank](https://make.fun/badge/btc-race-4h-20261129-1500/berkahmuse/btc-race-4h-syukuran/rank.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500)
[![reward](https://make.fun/badge/btc-race-4h-20261129-1500/berkahmuse/btc-race-4h-syukuran/reward.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500)

A cbBTC scalp bot for the make.fun 4-hour race on 1-minute bars
(competition: https://make.fun/bounty/btc-race-4h-20261129-1500).
Paper $1,000, long only, every order fills at the next bar's open.

## Strategy

**Engine A — dip ladder (the PnL engine).** Buy $100 rungs when the close
dips 6 / 14 / 22 / 30 / 38 bps below the trailing SMA(30) — five rungs,
$500 max exposure. Each rung is sold when it is +50 bps above its own
fill, and never sold at a loss: on this market the dip-buy edge only pays
when a rung is allowed to ride out the noise to its target. New rungs are
gated by a crash brake (no buy while the 10-bar return is below -40 bps),
a 20 bps entry band (buy only as the dip crosses the level, never deep
into a crash), and a 3-bar cooldown between rung buys.

**Engine B — pace flip (the guardrail engine).** The race window needs at
least 20 trades, and the ladder alone makes far fewer in quiet 4-hour
blocks. While the bot is behind a pace of one trade per 11 bars — and only
during the first 260 bars, i.e. the 240-bar race window — it holds a $110
unit long when the close is above its EMA(3) and flat when below. The flip
is deliberately small and pace-gated: it exists to clear the trade-count
bar, not to chase PnL.

Everything is deterministic: no clock, no environment, no randomness. All
decisions come from the bars the harness sends and the fills it reports.
Python 3.13 standard library only; the wire protocol is the kit's own
`makefun_bars` shim, vendored byte-identical under `vendor/`.

## Results (dev window, official kit grade-local, 3 identical runs)

- Net PnL: **+$4.34** (dev gate: > $0 — passes)
- Trades: **40**, max drawdown: **0.86%**, rejected orders: **0**
- Fresh 240-bar blocks (the race window is a fresh 240-bar run):
  **23–25 trades in every block**; worst block -$8.60 (crash block),
  best +$4.62 (rally block)

## Layout

- `main.py` — the bot (entrypoint, Python 3.13)
- `vendor/makefun_bars.py` — the kit SDK shim, byte-identical copy
- `.makefun/owner.json` — claim file for wallet
  `xbSnHDzJbEHX7tBx34BZ8HjJ2PVgVnMq6HEKaYGTS4j`
- `LICENSE` — MIT
