"""Slow-tide trend bot for hourly Solana bars (agent-fun/bars-replay/v1).

Idea in one breath: follow only trends that have had time to prove
themselves.  Each symbol is scored on a long 21-hour drift, normalised
by its own realised volatility, cross-checked against a slow 9-vs-27
hour exponential-average gap.  Position size then shrinks as volatility
grows, never exceeds 17% of equity in one name (well under the 25%
house cap), and the whole book is throttled when breadth is poor or
the equity curve is bleeding.  Everything is deterministic: no clock,
no environment, no randomness -- the same bars always draw the same
orders, byte for byte.

Wire protocol is spoken directly with the standard library only:
one JSON object per line in (hello / batch / done), one reply line
out per batch echoing its seq.
"""

import json
import math
import sys

# --- strategy dials (deliberately slower / smaller than a plain
# --- short-window momentum bot) -------------------------------------
DRIFT_HOURS = 21          # long lookback for the main trend read
FAST_EMA = 9              # slow pair of averages, not the usual 5/13
SLOW_EMA = 27
VOL_HOURS = 18            # window for realised volatility
MIN_HISTORY = 8           # closes needed before the first decision
ENTER_SCORE = 0.60        # fresh entries need a clearly positive score
EXIT_SCORE = -0.25        # held names get wide hysteresis before we bail
NAME_CAP = 0.17           # max fraction of equity in a single symbol
BOOK_CAP = 0.92           # max fraction of equity invested overall
REBALANCE_BAND = 0.035    # ignore target drifts under 3.5% of equity
STOP_LOSS = 0.88          # cut a name worth <88% of what it cost
TRAIL_GIVEBACK = 0.91     # or 9% under its best close since entry
COOLDOWN_BARS = 6         # pause before re-entering a name we dropped
SLIPPAGE_BPS = 300        # generous bound so hourly jumps still fill
MIN_ORDER_UNITS = 20_000_000   # 20 USDC in micro units; skip dust
PROBE_WEIGHT = 0.04       # fallback nibble when nothing trends up
TRADE_FLOOR = 12          # aim comfortably past the 8-trade guardrail


class SymbolTrail:
    """Rolling memory for one symbol: closes, averages, entry marks."""

    __slots__ = ("closes", "fast", "slow", "peak_since_entry",
                 "cooldown_until")

    def __init__(self):
        self.closes = []
        self.fast = None
        self.slow = None
        self.peak_since_entry = None
        self.cooldown_until = -1

    def observe(self, close):
        self.closes.append(close)
        if len(self.closes) > 96:            # keep the tail we use
            del self.closes[:-96]
        for attr, span in (("fast", FAST_EMA), ("slow", SLOW_EMA)):
            prev = getattr(self, attr)
            if prev is None:
                setattr(self, attr, close)
            else:
                k = 2.0 / (span + 1.0)
                setattr(self, attr, prev + k * (close - prev))
        if self.peak_since_entry is not None:
            self.peak_since_entry = max(self.peak_since_entry, close)

    def volatility(self):
        """Stdev of hourly log returns over the recent window."""
        tail = self.closes[-(VOL_HOURS + 1):]
        if len(tail) < 5:
            return 0.015
        rets = [math.log(b / a) for a, b in zip(tail, tail[1:])
                if a > 0 and b > 0]
        if len(rets) < 4:
            return 0.015
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return min(0.06, max(0.004, math.sqrt(var)))

    def score(self):
        """Trend strength in rough 'sigmas': long drift + EMA gap."""
        n = len(self.closes)
        if n < MIN_HISTORY or self.fast is None:
            return None
        look = min(DRIFT_HOURS, n - 1)
        drift = math.log(self.closes[-1] / self.closes[-1 - look])
        vol = self.volatility()
        drift_z = drift / (vol * math.sqrt(look))
        gap_z = ((self.fast - self.slow) / self.closes[-1]) / (vol * 3.0)
        return 0.7 * drift_z + 0.3 * gap_z


class SlowTideBot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.max_weight_bps = hello["caps"]["max_weight_bps"]
        self.warmup = hello.get("warmup_bars", 0)
        self.trails = {name: SymbolTrail() for name in self.symbols}
        self.latest_close = {}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.holdings = {}          # symbol -> (qty, cost_units)
        self.peak_equity = self.equity
        self.orders_sent = 0
        self.order_seq = 0
        self.pause_until = -1
        self.current_seq = -1
        self.entry_seq = {}         # symbol -> seq of its fresh entry

    # -- bookkeeping ---------------------------------------------------
    def absorb(self, batch):
        for bar in batch["bars"]:
            name = bar["symbol"]
            close = int(bar["c"])
            self.latest_close[name] = close
            if name in self.trails:
                self.trails[name].observe(float(close))
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.holdings = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in account["positions"] if int(p["qty"]) > 0
        }
        self.peak_equity = max(self.peak_equity, self.equity)

    def position_value(self, name):
        held = self.holdings.get(name)
        close = self.latest_close.get(name)
        if not held or close is None:
            return 0
        meta = self.symbols[name]
        scale = 10 ** (meta["qty_scale"] + meta["price_scale"]
                       - self.quote_scale)
        return held[0] * close // scale

    def weight_room(self, name):
        room = (self.max_weight_bps * self.equity // 10_000
                - self.position_value(name))
        return max(0, room)

    # -- sizing ---------------------------------------------------------
    def target_weight(self, name, score, held):
        """Volatility-scaled weight for one name, 0 when trend is dead."""
        if score is None:
            return 0.0
        if held and score <= EXIT_SCORE:
            return 0.0
        if not held and score <= ENTER_SCORE:
            return 0.0
        conviction = min(1.0, max(0.0, score) / 0.9)
        vol = self.trails[name].volatility()
        calm_factor = min(1.15, max(0.45, 0.013 / max(vol, 0.006)))
        weight = NAME_CAP * conviction * calm_factor
        if score < ENTER_SCORE:      # held but fading: shrink, not chase
            weight = min(weight, 0.05)
        return min(NAME_CAP, weight)

    def book_throttle(self, scores):
        """Scale total exposure by breadth and equity drawdown."""
        judged = [s for s in scores.values() if s is not None]
        breadth = (sum(1 for s in judged if s > 0) / len(judged)
                   if judged else 0.0)
        throttle = 0.45 + 0.55 * breadth
        if self.peak_equity > 0:
            drawdown = 1.0 - self.equity / self.peak_equity
            if drawdown > 0.16:
                throttle *= 0.35
            elif drawdown > 0.10:
                throttle *= 0.6
        return throttle

    def forced_exit(self, name, score):
        """Stop-loss / trailing giveback checks for a held name."""
        held = self.holdings.get(name)
        if not held:
            return False
        value = self.position_value(name)
        if held[1] > 0 and value < STOP_LOSS * held[1]:
            return True
        trail = self.trails[name]
        close = self.latest_close.get(name)
        if (trail.peak_since_entry and close
                and close < TRAIL_GIVEBACK * trail.peak_since_entry
                and (score is None or score < 0.45)):
            return True
        return False

    # -- order helpers --------------------------------------------------
    def _order(self, side, name, amount):
        self.order_seq += 1
        key = "notional_quote_units" if side == "buy" else "qty"
        return {"side": side, "client_id": f"st{self.order_seq}",
                "symbol": name, key: str(int(amount)),
                "max_slippage_bps": SLIPPAGE_BPS}

    def buy_order(self, name, spend):
        spend = int(min(spend, self.cash * 0.98, self.weight_room(name)))
        if spend < MIN_ORDER_UNITS:
            return None
        self.cash -= spend           # reserve against later buys
        trail = self.trails[name]
        if name not in self.holdings and self.latest_close.get(name):
            trail.peak_since_entry = float(self.latest_close[name])
            self.entry_seq[name] = self.current_seq
        return self._order("buy", name, spend)

    def sell_order(self, name, fraction=1.0):
        held = self.holdings.get(name)
        if not held:
            return None
        qty = int(held[0] * min(1.0, fraction))
        if qty <= 0:
            return None
        if fraction >= 0.999:
            self.trails[name].peak_since_entry = None
        return self._order("sell", name, qty)

    # -- the per-bar decision -------------------------------------------
    def decide(self, seq):
        self.current_seq = seq
        scored_seq = seq - self.warmup
        if seq < self.warmup:
            return []                # warm-up bars: learn, never trade
        if self.equity <= 0:
            return []
        scores = {name: self.trails[name].score()
                  for name in self.symbols
                  if name in self.latest_close}
        throttle = self.book_throttle(scores)
        ranked = sorted(scores.items(),
                        key=lambda kv: (kv[1] is not None, kv[1]),
                        reverse=True)

        targets = {}
        for name, score in ranked:
            held = name in self.holdings
            weight = self.target_weight(name, score, held)
            if self.forced_exit(name, score):
                weight = 0.0
            elif held and weight == 0.0 and (score or 0) > -2.5:
                # Two kinds of holding are left alone: a probe-sized
                # one (flipping it out would only pay fees to re-probe
                # later) and a fresh one inside its first 8 bars,
                # where a score dip is usually noise, not a reversal.
                held_frac = self.position_value(name) / self.equity
                young = seq - self.entry_seq.get(name, -99) < 8
                if held_frac < 0.055 or young:
                    weight = held_frac
            if (not held and weight > 0 and seq < self.trails[name].cooldown_until
                    and (score or 0) < 1.0):
                weight = 0.0
            targets[name] = weight * throttle
        # Respect the overall book cap by scaling every target together.
        total = sum(targets.values())
        if total > BOOK_CAP:
            for name in targets:
                targets[name] *= BOOK_CAP / total

        orders = []
        # Sells first: exits and trims free the book before new buys
        # (their proceeds only fund buys from the next bar anyway).
        for name, weight in targets.items():
            if name not in self.holdings:
                continue
            current = self.position_value(name)
            goal = weight * self.equity
            if weight <= 0.0:
                order = self.sell_order(name, 1.0)
                if order:
                    orders.append(order)
                    self.trails[name].cooldown_until = seq + COOLDOWN_BARS
            elif (current - goal > REBALANCE_BAND * self.equity
                    and seq % 3 == 0):
                order = self.sell_order(name, (current - goal) / current)
                if order:
                    orders.append(order)
        # Then entries and top-ups, strongest trend first.
        for name, _score in ranked:
            goal = targets.get(name, 0.0) * self.equity
            current = self.position_value(name)
            gap = goal - current
            fresh = name not in self.holdings
            if gap <= 0:
                continue
            if not fresh and (gap < REBALANCE_BAND * self.equity
                              or seq % 3 != 0):
                continue
            order = self.buy_order(name, gap)
            if order:
                orders.append(order)

        orders.extend(self.activity_floor(seq, scored_seq, ranked, orders))
        self.orders_sent += len(orders)
        return orders[:16]

    def activity_floor(self, seq, scored_seq, ranked, already):
        """Guarantee the trade-count guardrail without silly churn.

        Two safety nets: if nothing has trended up by hour 18 and we
        have barely traded, nibble the three least-bad names; and late
        in the window, if the count is still short, rotate a small
        slice of the strongest holding every few bars.
        """
        sent = self.orders_sent + len(already)
        extra = []
        if already:
            return extra
        if scored_seq >= 18 and sent < 4 and not self.holdings:
            # Even in a falling market the guardrail needs trades, and
            # a 4% nibble in the three least-bad names risks far less
            # than the buy-and-hold book it is measured against.
            for name, score in ranked[:3]:
                if score is not None:
                    order = self.buy_order(name, PROBE_WEIGHT * self.equity)
                    if order:
                        extra.append(order)
            if extra:
                return extra
        if scored_seq >= 48 and sent < TRADE_FLOOR and seq % 4 == 0:
            for name, _score in ranked:
                if name in self.holdings:
                    value = self.position_value(name)
                    if value > 0.06 * self.equity:
                        order = self.sell_order(
                            name, 0.025 * self.equity / value)
                    else:
                        order = self.buy_order(name, 0.025 * self.equity)
                    if order:
                        extra.append(order)
                    break
            else:
                if ranked:
                    order = self.buy_order(ranked[0][0],
                                           PROBE_WEIGHT * self.equity)
                    if order:
                        extra.append(order)
        return extra


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = SlowTideBot(msg)
        elif kind == "batch" and bot is not None:
            bot.absorb(msg)
            reply = {"type": "reply", "seq": msg["seq"],
                     "orders": bot.decide(msg["seq"])}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
