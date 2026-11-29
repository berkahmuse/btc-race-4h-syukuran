"""DipLadder PaceFlip -- @syukuran entry for btc-race-4h-20261129-1500.

A cbBTC scalp bot for the make.fun 4-hour race on 1-minute bars
(paper $1,000, long only, every order fills at the next bar's open).

Two engines, both deterministic (no clock, no environment, no randomness;
every decision comes from the bars the harness sends and the fills it
reports):

Engine A -- dip ladder (the PnL engine). Buy $100 rungs when the close
dips 6 / 14 / 22 / 30 / 38 bps below the trailing SMA(30): five rungs,
$500 max exposure. Each rung is sold at +50 bps above its own fill and
never at a loss. Rung buys are gated by a crash brake (no buy while the
10-bar return is below -40 bps), a 20 bps entry band (buy only as the dip
crosses the level, never deep into a crash) and a 3-bar cooldown between
rung buys.

Engine B -- pace flip (the guardrail engine). The race window needs at
least 20 trades and the ladder alone makes too few in quiet blocks. While
behind a pace of 1 trade per 10 bars -- and only during the first 260 bars
(the 240-bar race window) -- hold a $110 unit long when the close is above
its EMA(3) and flat when below. Small and pace-gated: it exists to clear
the trade-count bar, not to chase PnL.

Wire protocol: agent-fun/bars-replay/v1 via the vendored makefun_bars
shim. The harness sends one hello message, then one batch per minute,
then done; the bot answers every batch with exactly one reply echoing its
seq, carrying that batch's orders (at most one ladder buy and one flip
order per bar, plus sells as rungs hit their target). A batch carries the
bar that just closed, the fills of the orders sent on the previous batch,
and the account; the bot tracks each filled buy as a lot (quantity + fill
price) so a rung is always sold against its own fill.
"""

import os
import sys
from fractions import Fraction

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
RUNG_NOTIONAL = 100_000_000          # $100 per ladder rung, micro-USDC
FLIP_NOTIONAL = 110_000_000          # $110 pace-flip unit, micro-USDC
MIN_NOTIONAL = 100_000_000           # $100 minimum order size, micro-USDC
RUNG_LEVELS_BPS = (6, 14, 22, 30, 38)
RUNG_TARGET_BPS = 50                 # sell a rung +50 bps above its own fill
ENTRY_BAND_BPS = 20                  # buy only within 20 bps past the crossed level
CRASH_BRAKE_BPS = -40                # no ladder buy while 10-bar return < -40 bps
COOLDOWN_BARS = 3                    # bars between ladder rung buys
SMA_LEN = 30
PACE_BARS_PER_TRADE = 10             # flip active while behind 1 trade / 10 bars
PACE_WINDOW_BARS = 260               # flip buys only during the first 260 bars
MAX_SLIPPAGE_BPS = 500               # generous: a 1-minute BTC move rarely tops 5%


class Bot:
    """One run of the strategy: indicator history plus the open lots."""

    def __init__(self):
        self.closes = []             # closes, oldest first
        self.ema3 = None             # Fraction, EMA(3) of closes
        self.bar_index = -1          # scored bars seen (0-based; -1 before first)
        self.trades = 0              # filled orders so far (buys + sells)
        self.lots = {}               # buy client_id -> lot dict
        self.pending_buys = {}       # client_id -> {"kind", "rung"}
        self.pending_sells = {}      # sell client_id -> buy client_id of lot sold
        self.last_ladder_buy_bar = -10 ** 9
        self.prev_dip_bps = None     # dip of the previous scored bar

    # -- indicator helpers -------------------------------------------------

    def _note_close(self, close):
        self.closes.append(close)
        if self.ema3 is None:
            self.ema3 = Fraction(close)
        else:
            # EMA(3) alpha is 2 / (3 + 1) = 1/2: exact in Fractions.
            self.ema3 = (Fraction(close) + self.ema3) / 2

    def _sma30(self):
        return Fraction(sum(self.closes[-SMA_LEN:]), SMA_LEN)

    def _dip_bps(self):
        """How far the close sits below SMA(30), in bps (negative if above)."""
        sma = self._sma30()
        return (sma - self.closes[-1]) * 10000 / sma

    def _ret10_bps(self):
        """10-bar return in bps, or None before 11 closes."""
        if len(self.closes) < 11:
            return None
        old = self.closes[-11]
        return (self.closes[-1] - old) * 10000 / old

    def _behind_pace(self):
        return self.trades * PACE_BARS_PER_TRADE < self.bar_index

    def _rung_open(self, level):
        for lot in self.lots.values():
            if lot["kind"] == "ladder" and lot["rung"] == level:
                return True
        for info in self.pending_buys.values():
            if info["kind"] == "ladder" and info["rung"] == level:
                return True
        return False

    def _sellable(self, state, lot):
        """A sell must be worth >= $100 at the latest close, unless it
        empties the whole position (the harness allows that)."""
        value = state.value(SYMBOL, lot["qty"])
        return value >= MIN_NOTIONAL or len(self.lots) == 1

    # -- fill bookkeeping ---------------------------------------------------

    def _apply_fills(self, batch):
        for fill in batch.get("fills", []):
            cid = fill["client_id"]
            status = fill["status"]
            if cid in self.pending_buys:
                info = self.pending_buys.pop(cid)
                if status == "filled":
                    self.lots[cid] = {
                        "qty": int(fill["qty"]),
                        "price": int(fill["price"]),
                        "kind": info["kind"],
                        "rung": info["rung"],
                    }
                    self.trades += 1
                    if info["kind"] == "ladder":
                        # Cooldown runs between rung *buys* (fills), stamped
                        # at the decided bar: a rejected buy starts no
                        # cooldown, so the rung can be retried next bar.
                        self.last_ladder_buy_bar = info["bar"]
            elif cid in self.pending_sells:
                lot_cid = self.pending_sells.pop(cid)
                if status == "filled":
                    self.lots.pop(lot_cid, None)
                    self.trades += 1

    # -- main decision ------------------------------------------------------

    def on_batch(self, state, batch):
        self._apply_fills(batch)
        bar = None
        for candidate in batch.get("bars", []):
            if candidate["symbol"] == SYMBOL:
                bar = candidate
                break
        if bar is None:
            # No fresh bar for our symbol this minute: nothing to decide on.
            return []
        self._note_close(int(bar["c"]))
        if state.warming_up:
            # Warm-up bars build SMA/EMA history; orders on them are rejected.
            return []
        self.bar_index += 1
        close = self.closes[-1]
        orders = []
        spend = 0  # quote units of buys already decided in this reply

        # --- sells: ladder rungs at +50 bps over their own fill, flip unit
        # --- when the close drops below its EMA(3).
        selling = set(self.pending_sells.values())
        for buy_cid, lot in list(self.lots.items()):
            if buy_cid in selling:
                continue
            if lot["kind"] == "ladder":
                if close * 10000 >= lot["price"] * (10000 + RUNG_TARGET_BPS):
                    if self._sellable(state, lot):
                        cid = state.client_id()
                        orders.append({"side": "sell", "client_id": cid,
                                       "symbol": SYMBOL, "qty": str(lot["qty"]),
                                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
                        self.pending_sells[cid] = buy_cid
            else:  # flip unit
                if self.ema3 is not None and Fraction(close) < self.ema3:
                    if self._sellable(state, lot):
                        cid = state.client_id()
                        orders.append({"side": "sell", "client_id": cid,
                                       "symbol": SYMBOL, "qty": str(lot["qty"]),
                                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
                        self.pending_sells[cid] = buy_cid

        # --- Engine A: dip ladder. Buy one rung per bar, only as the dip
        # --- crosses its level (previous bar below it, this bar at it and
        # --- within the 20 bps entry band), gated by the crash brake and
        # --- the 3-bar cooldown.
        if len(self.closes) >= SMA_LEN:
            dip = self._dip_bps()
            ret10 = self._ret10_bps()
            brake_ok = ret10 is None or ret10 >= CRASH_BRAKE_BPS
            cooled = self.bar_index - self.last_ladder_buy_bar >= COOLDOWN_BARS
            if brake_ok and cooled and self.prev_dip_bps is not None:
                for level in RUNG_LEVELS_BPS:
                    if self._rung_open(level):
                        continue
                    if self.prev_dip_bps < level <= dip <= level + ENTRY_BAND_BPS:
                        if state.cash - spend >= RUNG_NOTIONAL:
                            cid = state.client_id()
                            orders.append({"side": "buy", "client_id": cid,
                                           "symbol": SYMBOL,
                                           "notional_quote_units": str(RUNG_NOTIONAL),
                                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
                            self.pending_buys[cid] = {"kind": "ladder", "rung": level,
                                                      "bar": self.bar_index}
                            spend += RUNG_NOTIONAL
                        break
            self.prev_dip_bps = dip

        # --- Engine B: pace flip. Only while behind 1 trade / 10 bars and
        # --- only during the first 260 bars; hold the $110 unit long when
        # --- the close is above EMA(3), flat when below (the flat side is
        # --- handled by the sell loop above).
        flip_open = any(lot["kind"] == "flip" for lot in self.lots.values())
        flip_pending = any(info["kind"] == "flip"
                           for info in self.pending_buys.values())
        if (not flip_open and not flip_pending
                and self.bar_index < PACE_WINDOW_BARS
                and self.ema3 is not None and Fraction(close) > self.ema3
                and self._behind_pace()
                and state.cash - spend >= FLIP_NOTIONAL):
            cid = state.client_id()
            orders.append({"side": "buy", "client_id": cid,
                           "symbol": SYMBOL,
                           "notional_quote_units": str(FLIP_NOTIONAL),
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            self.pending_buys[cid] = {"kind": "flip", "rung": None}
            spend += FLIP_NOTIONAL

        return orders


def main():
    makefun_bars.run(Bot().on_batch)


if __name__ == "__main__":
    main()
