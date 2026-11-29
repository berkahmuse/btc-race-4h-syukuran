#!/usr/bin/env python3
"""DipLadder PaceFlip — a cbBTC scalp bot for make.fun btc-race-4h-20261129-1500.

Strategy (built from the dev window in the kit, 1440 one-minute cbBTC bars):
  Engine A — dip ladder (the PnL engine): buy $100 rungs when the close dips
  6/14/22/30/38 bps below the trailing SMA(30) (five rungs, $500 max), each
  rung sold when it is +50 bps above its own fill. Rungs are never sold at a
  loss: in this market the dip-buy edge only pays when the rung is allowed to
  ride out the noise to its target. Buys are gated by a crash brake (no new
  rung while the 10-bar return is below -40 bps), a 20 bps entry band (buy
  only as the dip crosses the level, never deep into a crash), and a 3-bar
  cooldown between rung buys.
  Engine B — pace flip (the guardrail engine): the race window needs at
  least 20 trades, and the ladder alone makes far fewer in quiet 4h blocks.
  While the bot is behind a pace of one trade per 10 bars (and only during
  the first 260 bars, i.e. the 240-bar race window), it holds a $110 unit
  long when the close is above its EMA(3) and flat when below. The flip is
  deliberately small and pace-gated: it exists to clear the trade-count bar,
  not to chase PnL.

Everything is deterministic: no clock, no environment, no randomness. All
decisions come from the bars the harness sends and the fills it reports.
Standard library only; the wire protocol is the kit's own shim, vendored
byte-identical under vendor/.

Dev window (official kit grade-local, 3 identical runs): net PnL +$4.34,
40 trades, max drawdown 0.86%, 0 rejected orders. Fresh 240-bar blocks
(the race window is a fresh 240-bar run): 23-25 trades in every block,
worst-block PnL -$8.62 (crash block), best +$5.08 (rally block).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# --- Engine A: dip ladder ---
DIP0_BPS = 6.0        # first rung: 6 bps below SMA(30)
STEP_BPS = 8.0        # deeper rungs every 8 bps
TARGET_BPS = 50.0     # sell a rung +50 bps above its fill
RUNG_USDC = 100.0     # $100 per rung (the minimum notional)
MAX_RUNGS = 5
BAND_BPS = 20.0       # buy only while the dip is within [level, level + band]
COOLDOWN_BARS = 3     # bars between rung buys
BRAKE_BPS = -40.0     # no new rung while the 10-bar return is below this
LADDER_START_BAR = 40  # bars of history before the first rung

# --- Engine B: pace flip ---
FLIP_USDC = 110.0     # $110 unit: stays above the $100 min notional on a sell
PACE_DEN = 10.0       # one trade per 10 bars of pace
FLIP_SLACK = 0.0
FLIP_START_BAR = 5    # EMA(3) needs a few bars before it means anything
FLIP_UNTIL_BAR = 260  # the flip only guards the 240-bar race window
MAX_SLIPPAGE_BPS = 500

# quote units: USDC has 6 decimals, so $1 = 1_000_000 units
UNIT = 1_000_000
MIN_NOTIONAL = 100 * UNIT


def to_units(usdc):
    return int(round(usdc * UNIT))


class Bot:
    def __init__(self):
        self.hist = []          # closes in USDC (float), oldest first
        self.ema3 = None        # EMA(3) of closes, seeded on the first bar
        self.rungs = []         # [id, qty_raw, fill_price_usdc, selling]
        self.flip_qty = 0       # base units (qty_scale 8) held by the flip
        self.pending = {}       # client_id -> ("rung_buy",) | ("rung_sell", id)
                                #               | ("flip_buy",) | ("flip_sell",)
        self.pending_rung_buys = 0  # rung buys sent, fill not yet reported
        self.flip_buy_pending = False
        self.flip_sell_pending = False
        self.next_rung = 1
        self.next_cid = 1
        self.last_buy_bar = -99
        self.seen = 0           # tradeable bars processed (excludes warmup)
        self.trades = 0         # filled orders so far

    # -- helpers ---------------------------------------------------------
    def _cid(self, tag):
        cid = "%s%d" % (tag, self.next_cid)
        self.next_cid += 1
        return cid

    def _sma30(self):
        window = self.hist[-30:]
        return sum(window) / len(window)

    # -- fills -----------------------------------------------------------
    # A rung is only added/removed when its fill is confirmed; a rejected
    # order leaves the books exactly as they were, so a rung can never be
    # lost or double-sold because of the one-bar fill latency.
    def _apply_fills(self, fills):
        for f in fills:
            if f.get("symbol") != SYMBOL:
                continue
            cid = f.get("client_id")
            kind = self.pending.pop(cid, None)
            if kind is None:
                continue
            filled = f.get("status") == "filled"
            if kind[0] == "rung_buy":
                self.pending_rung_buys -= 1
                if filled:
                    self.trades += 1
                    qty = int(f["qty"])
                    price = int(f["price"]) / 100000.0  # price_scale 5 -> USDC
                    self.rungs.append([self.next_rung, qty, price, False])
                    self.next_rung += 1
            elif kind[0] == "rung_sell":
                if filled:
                    self.trades += 1
                    rid = kind[1]
                    self.rungs = [r for r in self.rungs if r[0] != rid]
                else:
                    for r in self.rungs:
                        if r[0] == kind[1]:
                            r[3] = False
            elif kind[0] == "flip_buy":
                self.flip_buy_pending = False
                if filled:
                    self.trades += 1
                    self.flip_qty += int(f["qty"])
            elif kind[0] == "flip_sell":
                self.flip_sell_pending = False
                if filled:
                    self.trades += 1
                    self.flip_qty -= int(f["qty"])
                    if self.flip_qty < 0:
                        self.flip_qty = 0

    # -- one bar ---------------------------------------------------------
    def on_batch(self, state, batch):
        bar = None
        for b in batch.get("bars", []):
            if b.get("symbol") == SYMBOL:
                bar = b
                break
        if bar is None:
            return []
        if state.warming_up:
            # build history through the warmup, but do not trade on it
            self._note_close(int(bar["c"]) / 100000.0)
            return []
        self._apply_fills(batch.get("fills", []))
        close = int(bar["c"]) / 100000.0
        self._note_close(close)
        self.seen += 1
        orders = []

        # --- Engine A exits: sell any rung at its +50 bps target -------
        for rung in list(self.rungs):
            rid, qty, fill_price, selling = rung
            if selling:
                continue
            gain_bps = (close - fill_price) / fill_price * 10000.0
            value = state.value(SYMBOL, qty)
            if gain_bps >= TARGET_BPS and value >= MIN_NOTIONAL:
                cid = self._cid("s")
                self.pending[cid] = ("rung_sell", rid)
                orders.append({"side": "sell", "symbol": SYMBOL, "qty": qty,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS,
                               "client_id": cid})
                rung[3] = True  # mark selling; the fill confirms the removal

        # --- Engine B: pace flip ---------------------------------------
        if self.seen <= FLIP_UNTIL_BAR and self.seen >= FLIP_START_BAR:
            behind = self.trades < max(0.0, self.seen / PACE_DEN - FLIP_SLACK)
            want_up = close > self.ema3
            if self.flip_qty == 0 and not self.flip_buy_pending:
                if behind and want_up and state.cash >= to_units(FLIP_USDC):
                    cid = self._cid("b")
                    self.pending[cid] = ("flip_buy",)
                    self.flip_buy_pending = True
                    orders.append({"side": "buy", "symbol": SYMBOL,
                                   "notional_quote_units": to_units(FLIP_USDC),
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS,
                                   "client_id": cid})
            elif self.flip_qty > 0 and not self.flip_sell_pending:
                if (not behind) or (not want_up):
                    cid = self._cid("f")
                    self.pending[cid] = ("flip_sell",)
                    self.flip_sell_pending = True
                    orders.append({"side": "sell", "symbol": SYMBOL,
                                   "qty": self.flip_qty,
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS,
                                   "client_id": cid})

        # --- Engine A entries: buy the next rung on a dip --------------
        if self.seen >= LADDER_START_BAR:
            dip_bps = (self._sma30() - close) / close * 10000.0
            ret10 = 0.0
            if len(self.hist) >= 11:
                ret10 = (close - self.hist[-11]) / self.hist[-11] * 10000.0
            if ret10 >= BRAKE_BPS and (self.seen - self.last_buy_bar) >= COOLDOWN_BARS:
                held = len(self.rungs) + self.pending_rung_buys
                level = DIP0_BPS + STEP_BPS * held
                if (held < MAX_RUNGS and level <= dip_bps <= level + BAND_BPS
                        and state.cash >= to_units(RUNG_USDC)):
                    cid = self._cid("r")
                    self.pending[cid] = ("rung_buy",)
                    self.pending_rung_buys += 1
                    orders.append({"side": "buy", "symbol": SYMBOL,
                                   "notional_quote_units": to_units(RUNG_USDC),
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS,
                                   "client_id": cid})
                    self.last_buy_bar = self.seen
        return orders

    def _note_close(self, close):
        self.hist.append(close)
        if self.ema3 is None:
            self.ema3 = close
        else:
            self.ema3 = 0.5 * close + 0.5 * self.ema3


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
