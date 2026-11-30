#!/usr/bin/env python3
"""BTC dip-bounce + momentum bot for make.fun bars-replay/v1.

Competition: btc-race-24h-20261130-0200. One symbol (CBBTC), one-minute
bars, paper $1,000 USDC, long only, 1,440-bar windows.

Strategy, frozen from the validated design (dev PnL +$37.97, 2 fills,
max drawdown 0.84% on the dev window):

  Entry, 100% of cash, when either leg fires:
    (a) dip leg: the close sits at least 200 bps below the trailing
        360-bar high AND the trailing 10-bar return is at least +10 bps
        (the bounce has started); or
    (b) momentum leg: the trailing 30-bar return is at least +40 bps.
  Exit the whole position on whichever fires first:
    - 100 bps trailing stop below the highest close since entry,
    - 150 bps stop-loss below the entry fill price,
    - 400 bps take-profit above the entry fill price,
    - 480 bars since the entry decision.
  After any exit, a 240-bar cooldown before the next main-signal entry.
  No main-signal entry in the last 120 bars of the window.

  Insurance, so the entry always makes at least one race trade:
    - if no buy has ever filled by scored bar 1200, buy a $100 lot on
      the next bar whose trailing 30-bar return is at least +20 bps;
    - if still nothing by scored bar 1380, buy a $100 lot outright.
    The insurance buy is a real position: the exit rules above apply
    to it too. It bypasses the no-entry tail on purpose.

Rules of the road, all from the kit's RULES.txt:
  - stdlib only; no clock, no environment, no files, no network,
    no randomness: every decision is a pure function of the bars
    seen so far, so the two grading runs match byte for byte.
  - integer basis-point math throughout (no floats anywhere near
    a threshold), so there is no rounding drift between runs.
  - no orders on warm-up batches or on the window's last bar.
  - sequential client ids: b-<n> for main buys, p-<n> for insurance
    buys, s-<n> for sells; max_slippage_bps 300 on every order.

Protocol (agent-fun/bars-replay/v1, NDJSON over stdin/stdout):
  hello -> {seed, symbols, capital, caps, fees, warmup_bars?}
  batch -> {seq, bars: [{symbol, o, h, l, c, v, t}], account, fills}
  done  -> the window is over; exit quietly.
A batch's bar is the bar that just closed; an order decided on a
batch fills at the next bar's open, and the fill is reported in the
next batch. "Scored bar" means the batch sequence minus warm-up
bars; this competition has no warm-up, so scored bar == seq.
"""

import json
import sys

SYMBOL = "CBBTC"

# Window shape, from the kit: 1,440 one-minute bars, no warm-up.
TOTAL_BARS = 1440
LAST_BAR_SEQ = TOTAL_BARS - 1

# Money: quote_scale 6, so $1 = 1,000,000 quote units.
QUOTE_UNITS_PER_DOLLAR = 1_000_000
INSURANCE_NOTIONAL = 100 * QUOTE_UNITS_PER_DOLLAR

# Strategy thresholds, in basis points (1 bp = 0.01%).
DIP_BPS = 200          # leg (a): close this far below trailing 360-bar high
BOUNCE_BPS = 10        # leg (a): trailing 10-bar return must be at least this
MOMENTUM_BPS = 40      # leg (b): trailing 30-bar return must be at least this
INSURANCE_MOMENTUM_BPS = 20  # insurance stage 1: 30-bar return trigger
TRAIL_STOP_BPS = 100   # exit: below the peak close since entry
STOP_LOSS_BPS = 150    # exit: below the entry fill price
TAKE_PROFIT_BPS = 400  # exit: above the entry fill price

# Windows, in bars.
HIGH_WINDOW = 360
BOUNCE_WINDOW = 10
MOMENTUM_WINDOW = 30
MAX_HOLD_BARS = 480
COOLDOWN_BARS = 240
TAIL_NO_ENTRY_BARS = 120
INSURANCE_ARM_BAR = 1200
INSURANCE_FORCE_BAR = 1380

MAX_SLIPPAGE_BPS = 300


def bps_below(price, reference, bps):
    """True when price sits at least `bps` below `reference`.

    Exact integer math: (reference - price) * 10000 >= bps * reference.
    """
    return (reference - price) * 10000 >= bps * reference


def bps_above(price, reference, bps):
    """True when price sits at least `bps` above `reference`."""
    return (price - reference) * 10000 >= bps * reference


def return_at_least(now, then, bps):
    """True when (now - then) / then is at least `bps` basis points."""
    return (now - then) * 10000 >= bps * then


class Bot:
    """One run of the strategy. No state survives a batch boundary
    except what is stored on this object, and none of it depends on
    anything outside the messages the harness sends."""

    def __init__(self):
        self.warmup_bars = 0
        self.closes = []          # closes, in the order the bars arrived
        self.entry = None         # {price, seq, peak} while holding
        self.exit_seq = None      # decision seq of the last sell sent
        self.ever_bought = False  # any buy fill seen this run
        self.pending_buy = None   # {"seq", "kind"} of a buy sent, fill unseen
        self.pending_sell = False
        self.insurance_sent = False
        self.buy_n = 0
        self.ins_n = 0
        self.sell_n = 0

    def handle_hello(self, msg):
        warmup = msg.get("warmup_bars")
        if isinstance(warmup, int) and warmup >= 0:
            self.warmup_bars = warmup

    def handle_batch(self, msg):
        seq = msg["seq"]
        scored = seq - self.warmup_bars
        bars = msg.get("bars") or []
        for bar in bars:
            if bar.get("symbol") == SYMBOL:
                self.closes.append(int(bar["c"]))
        self._apply_fills(msg.get("fills") or [], seq)
        orders = self._decide(seq, scored, msg.get("account") or {})
        return {"type": "reply", "seq": seq, "orders": orders}

    def _apply_fills(self, fills, seq):
        for fill in fills:
            status = fill.get("status")
            if status == "filled":
                if fill.get("side") == "buy":
                    self.ever_bought = True
                    # The entry seq is the seq this session sent the buy
                    # on, kept in pending_buy: the fill's decided_bar
                    # is a millisecond timestamp, not a seq.
                    entry_seq = seq
                    if self.pending_buy is not None:
                        entry_seq = self.pending_buy["seq"]
                    self.pending_buy = None
                    # The peak starts at the fill bar's own close,
                    # the first close observed while holding.
                    peak = self.closes[-1] if self.closes else int(fill["price"])
                    self.entry = {
                        "price": int(fill["price"]),
                        "seq": entry_seq,
                        "peak": peak,
                    }
                elif fill.get("side") == "sell":
                    self.pending_sell = False
                    self.entry = None
            elif status == "rejected":
                # A rejected order never moved anything: clear the
                # pending flag so the next batch can try again with
                # the same intent and a fresh client id.
                if fill.get("side") == "buy":
                    self.pending_buy = None
                elif fill.get("side") == "sell":
                    self.pending_sell = False

    def _decide(self, seq, scored, account):
        # Never trade on warm-up batches or on the window's last bar.
        if scored < 0 or seq >= LAST_BAR_SEQ:
            return []
        if not self.closes:
            return []

        close = self.closes[-1]
        cash = int(account.get("cash_quote_units", 0) or 0)
        positions = account.get("positions") or []
        held_qty = 0
        for pos in positions:
            if pos.get("symbol") == SYMBOL:
                held_qty = int(pos.get("qty", 0) or 0)

        if held_qty > 0 and self.entry is not None and not self.pending_sell:
            order = self._maybe_exit(seq, close, held_qty)
            if order is not None:
                return [order]
            return []

        if held_qty > 0 or self.pending_buy or self.pending_sell:
            return []

        # Flat: look for an entry.
        if scored < TOTAL_BARS - TAIL_NO_ENTRY_BARS:
            if self.exit_seq is None or seq - self.exit_seq >= COOLDOWN_BARS:
                if self._main_signal(close):
                    self.buy_n += 1
                    self.pending_buy = {"seq": seq, "kind": "b"}
                    return [self._buy_order("b-%d" % self.buy_n, cash)]

        # Insurance: only while no buy has ever filled.
        if not self.ever_bought and not self.insurance_sent:
            if scored >= INSURANCE_FORCE_BAR:
                self.ins_n += 1
                self.insurance_sent = True
                self.pending_buy = {"seq": seq, "kind": "p"}
                return [self._buy_order("p-%d" % self.ins_n, INSURANCE_NOTIONAL)]
            if scored >= INSURANCE_ARM_BAR and self._momentum_at_least(
                close, INSURANCE_MOMENTUM_BPS
            ):
                self.ins_n += 1
                self.insurance_sent = True
                self.pending_buy = {"seq": seq, "kind": "p"}
                return [self._buy_order("p-%d" % self.ins_n, INSURANCE_NOTIONAL)]

        return []

    def _main_signal(self, close):
        # Leg (a): dip below the trailing high, with the bounce on.
        high = max(self.closes[-HIGH_WINDOW:])
        ten_back = self._return_over(BOUNCE_WINDOW)
        if (
            ten_back is not None
            and bps_below(close, high, DIP_BPS)
            and return_at_least(close, ten_back, BOUNCE_BPS)
        ):
            return True
        # Leg (b): straight 30-bar momentum.
        if self._momentum_at_least(close, MOMENTUM_BPS):
            return True
        return False

    def _return_over(self, window):
        """The close `window` bars ago, or None when too few bars."""
        if len(self.closes) > window:
            return self.closes[-window - 1]
        return None

    def _momentum_at_least(self, close, bps):
        then = self._return_over(MOMENTUM_WINDOW)
        if then is None:
            return False
        return return_at_least(close, then, bps)

    def _maybe_exit(self, seq, close, held_qty):
        entry = self.entry
        # The trailing stop follows the highest close since entry.
        if close > entry["peak"]:
            entry["peak"] = close
        price = entry["price"]
        if bps_below(close, entry["peak"], TRAIL_STOP_BPS):
            return self._sell_order(seq, held_qty)
        if bps_below(close, price, STOP_LOSS_BPS):
            return self._sell_order(seq, held_qty)
        if bps_above(close, price, TAKE_PROFIT_BPS):
            return self._sell_order(seq, held_qty)
        if seq - entry["seq"] >= MAX_HOLD_BARS:
            return self._sell_order(seq, held_qty)
        return None

    def _sell_order(self, seq, qty):
        self.sell_n += 1
        self.pending_sell = True
        # The cooldown counts from the decision seq.
        self.exit_seq = seq
        return {
            "symbol": SYMBOL,
            "side": "sell",
            "qty": str(qty),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
            "client_id": "s-%d" % self.sell_n,
        }

    def _buy_order(self, client_id, notional):
        return {
            "symbol": SYMBOL,
            "side": "buy",
            "notional_quote_units": str(int(notional)),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
            "client_id": client_id,
        }

def main():
    bot = Bot()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot.handle_hello(msg)
        elif kind == "batch":
            reply = bot.handle_batch(msg)
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
