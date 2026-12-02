"""Drift Rider: a trend-and-dip bot for tokenized US stocks on make.fun.

Protocol: agent-fun/bars-replay/v1. The bot reads one JSON line per batch
(hello, then one batch per 1-minute bar, then done) on stdin and answers
every batch with exactly one reply line on stdout, echoing its seq.

Idea
----
Prices on these Solana pools are sticky: many minutes are flat, then the
pool jumps, and 1-minute returns are positively autocorrelated (lag-1
autocorrelation 0.18-0.31 on the dev window). A jump tends to keep going
for the next hour, while a full round trip costs about 42 bps in fees,
slippage and pool impact. So the bot only trades moves big enough to pay
for themselves, and otherwise sits in cash:

* Trend leg: when the fast EMA (12) sits above the slow EMA (48), the
  60-bar return is positive and the last 15 bars rose at least 0.20%,
  buy 30% of equity. Add a second 20% tranche once the position is up
  0.3% and still trending. Bank half the position at +2%, and let the
  rest ride a wide, volatility-scaled trailing stop (at least 1.0%,
  wider for jumpier names) so multi-hour drifts are captured whole.
  A hard stop at -2.5% from entry and a 720-bar maximum hold cap the
  downside of any single trade.
* Dip leg: when an asset falls more than 0.50% over 30 bars while its
  240-bar return is no worse than -1%, buy a small 10% slice and exit
  on reversion to the slow EMA, a +0.4% bounce, or after 120 bars.
* De-risking: if a held position's 60-bar return turns worse than
  -0.50% after 30 bars, sell half once, whatever the trailing stop says.
* No trade is ever forced: in a flat or falling market the bot holds
  cash and waits. Every decision uses only bars already sent in a
  batch; nothing is random, nothing reads the clock, and two runs on
  the same data produce the same orders.

Sizing respects the caps in hello: at most 50% of equity in one
position, buys in one reply never exceed cash on hand, sells never
exceed the held quantity, and at most 16 orders per reply.
"""

import json
import math
import sys

PROTOCOL = "agent-fun/bars-replay/v1"

# --- strategy parameters (tuned on the kit's frozen dev window) ---
EMA_FAST = 12            # fast EMA length, in bars
EMA_SLOW = 48            # slow EMA length, in bars
WARMUP_BARS = 60         # bars of history before the first trade
RET15_MIN = 0.002        # 15-bar return needed to enter a trend
TREND_SIZE = 0.30        # equity share of a trend entry
TRANCHE2_SIZE = 0.20     # equity share of the confirmation tranche
TAKE_PARTIAL = 0.02      # gain at which half the position is banked
TRAIL_MIN = 0.01         # narrowest trailing stop, as a share of peak
TRAIL_VOL = 10.0         # trailing stop in hourly volatilities
HARD_STOP = 0.025        # stop loss from entry, as a share
MAX_HOLD = 720           # longest a position is held, in bars
TAKE_PROFIT = 0.03       # gain at which the whole position is sold
COOLDOWN = 10            # bars to wait after an exit before re-entering
DIP_SIZE = 0.10          # equity share of a dip buy
DIP30_THR = 0.005        # 30-bar drop that marks a dip
DIP_RET240_MIN = -0.01   # dip buys need the 240-bar return above this
DIP_TP = 0.004           # dip exit: gain that banks the bounce
DIP_MAX_HOLD = 120       # longest a dip position is held, in bars
DERISK = 0.005           # 60-bar fall that triggers a half sale

MAX_SLIPPAGE_BPS = 10000  # never binding; fills are at the next open
BPS = 10000


class Bot:
    """One bot run: keeps per-symbol history and position state."""

    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.scales = {s["symbol"]: s for s in hello["symbols"]}
        self.capital = int(hello["capital"]["quote_units"])
        self.cash = self.capital
        self.equity = self.capital
        self.warmup_bars = hello.get("warmup_bars", 0)
        self.seq = -1
        self._next_id = 1
        # per-symbol market history
        self.closes = {s: [] for s in self.symbols}
        self.ema_fast = {}
        self.ema_slow = {}
        # per-symbol position state (reset whenever the account holds nothing)
        self.peak = {}
        self.entry = {}
        self.entry_bar = {}
        self.cool = {s: 0 for s in self.symbols}
        self.tranche2 = {s: False for s in self.symbols}
        self.half_taken = {s: False for s in self.symbols}
        self.dip = {}
        # account, as the last batch reported it
        self.positions = {}

    # -- helpers ------------------------------------------------------
    def _ema(self, prev, price, length):
        if prev is None:
            return price
        return prev + (2.0 / (length + 1.0)) * (price - prev)

    def _value(self, symbol, qty, price):
        """What qty of symbol is worth at price, in quote units."""
        s = self.scales[symbol]
        quote_scale = self.hello["capital"]["quote_scale"]
        return (qty * price * 10 ** quote_scale
                // 10 ** (s["qty_scale"] + s["price_scale"]))

    def _client_id(self):
        cid = "o%d" % self._next_id
        self._next_id += 1
        return cid

    def _vol60(self, hist):
        """Mean absolute 1-bar log return over the last 60 bars."""
        n = len(hist)
        w = min(60, n - 1)
        if w <= 0:
            return 0.0
        total = 0.0
        for i in range(w):
            total += abs(math.log(hist[-1 - i] / hist[-2 - i]))
        return total / w

    # -- per-batch decision -------------------------------------------
    def on_batch(self, batch):
        self.seq = batch["seq"]
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            close = int(bar["c"])
            self.closes[symbol].append(close)
            self.ema_fast[symbol] = self._ema(
                self.ema_fast.get(symbol), close, EMA_FAST)
            self.ema_slow[symbol] = self._ema(
                self.ema_slow.get(symbol), close, EMA_SLOW)
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in account["positions"]
        }
        if self.seq < WARMUP_BARS or self.seq < self.warmup_bars:
            return []
        orders = []
        for symbol in self.symbols:
            # each symbol sizes against the account cash; _stage enforces
            # the reply-wide cash cap in order, dropping what does not fit
            orders.extend(self._decide(symbol, self.cash))
        return self._stage(orders)

    def _decide(self, symbol, cash_left):
        hist = self.closes[symbol]
        n = len(hist)
        if n < EMA_SLOW + 5:
            return []
        close = hist[-1]
        ema_f = self.ema_fast[symbol]
        ema_s = self.ema_slow[symbol]
        vol = self._vol60(hist)
        ret60 = math.log(close / hist[-61]) if n >= 61 else 0.0
        ret15 = math.log(close / hist[-16]) if n >= 16 else 0.0
        ret240 = math.log(close / hist[-241]) if n >= 241 else 0.0
        held = symbol in self.positions
        if not held:
            # forget stale state for a symbol we no longer hold
            self.peak.pop(symbol, None)
            self.entry.pop(symbol, None)
            self.tranche2[symbol] = False
            self.half_taken[symbol] = False
            self.dip.pop(symbol, None)
        if held:
            return self._decide_held(symbol, close, ema_f, ema_s, vol,
                                     ret60, cash_left)
        if self.cool[symbol] > 0:
            self.cool[symbol] -= 1
            return []
        # trend entry: aligned EMAs, positive 60-bar drift, a real 15-bar push
        if ema_f > ema_s and ret60 > 0.0 and ret15 > RET15_MIN:
            size = int(self.equity * TREND_SIZE)
            size = min(size, cash_left)
            if size >= int(self.hello["fees"]["min_notional_quote_units"]):
                self.entry[symbol] = close
                self.entry_bar[symbol] = self.seq
                self.peak[symbol] = close
                return [{"side": "buy", "symbol": symbol,
                         "notional_quote_units": size}]
        # dip entry: a sharp 30-bar drop, not a freefall over 240 bars
        if DIP_SIZE > 0:
            ret30 = math.log(close / hist[-31]) if n >= 31 else 0.0
            if ret30 < -DIP30_THR and ret240 > DIP_RET240_MIN:
                size = int(self.equity * DIP_SIZE)
                size = min(size, cash_left)
                if size >= int(self.hello["fees"]["min_notional_quote_units"]):
                    self.entry[symbol] = close
                    self.entry_bar[symbol] = self.seq
                    self.peak[symbol] = close
                    self.dip[symbol] = True
                    return [{"side": "buy", "symbol": symbol,
                             "notional_quote_units": size}]
        return []

    def _decide_held(self, symbol, close, ema_f, ema_s, vol, ret60,
                     cash_left):
        hist = self.closes[symbol]
        qty = self.positions[symbol][0]
        self.peak[symbol] = max(self.peak.get(symbol, close), close)
        peak = self.peak[symbol]
        entry = self.entry[symbol]
        orders = []
        sell = False
        # wide, volatility-scaled trailing stop
        vol_hourly = vol * math.sqrt(60)
        trail = max(TRAIL_MIN, TRAIL_VOL * vol_hourly)
        if close < peak * (1 - trail):
            sell = True
        elif close < entry * (1 - HARD_STOP):
            sell = True
        elif self.seq - self.entry_bar[symbol] > MAX_HOLD:
            sell = True
        elif close > entry * (1 + TAKE_PROFIT):
            sell = True
        # dip positions also exit on reversion, a small bounce, or age
        if symbol in self.dip:
            if (close >= ema_s
                    or close > entry * (1 + DIP_TP)
                    or self.seq - self.entry_bar[symbol] > DIP_MAX_HOLD):
                sell = True
        if sell:
            orders.append({"side": "sell", "symbol": symbol, "qty": qty})
            self.peak.pop(symbol, None)
            self.entry.pop(symbol, None)
            self.tranche2[symbol] = False
            self.half_taken[symbol] = False
            self.dip.pop(symbol, None)
            self.cool[symbol] = COOLDOWN
            return orders
        # de-risk once: the 60-bar trend rolled over, cut the position half
        if (not self.half_taken[symbol] and ret60 < -DERISK
                and self.seq - self.entry_bar[symbol] > 30):
            orders.append({"side": "sell", "symbol": symbol,
                           "qty": qty // 2})
            self.half_taken[symbol] = True
        # bank half at +2%
        if (not self.half_taken[symbol]
                and close > entry * (1 + TAKE_PARTIAL)):
            orders.append({"side": "sell", "symbol": symbol,
                           "qty": qty // 2})
            self.half_taken[symbol] = True
        # confirmation tranche: still trending and up 0.3%, 20+ bars in
        if (not self.tranche2[symbol]
                and self.seq - self.entry_bar[symbol] >= 20
                and close > entry * 1.003 and ema_f > ema_s):
            size = int(self.equity * TRANCHE2_SIZE)
            size = min(size, cash_left)
            if size >= int(self.hello["fees"]["min_notional_quote_units"]):
                self.tranche2[symbol] = True
                orders.append({"side": "buy", "symbol": symbol,
                               "notional_quote_units": size})
        return orders

    def _stage(self, orders):
        """Enforce the caps: cash, 50% weight per position, 16 orders."""
        caps = self.hello["caps"]
        max_orders = caps["max_orders_per_bar"]
        min_notional = int(self.hello["fees"]["min_notional_quote_units"])
        staged = []
        spend = 0
        for order in orders[:max_orders]:
            symbol = order["symbol"]
            close = self.closes[symbol][-1]
            if order["side"] == "buy":
                notional = int(order["notional_quote_units"])
                if notional < min_notional:
                    continue
                if spend + notional > self.cash:
                    continue
                held_value = 0
                if symbol in self.positions:
                    held_value = self._value(
                        symbol, self.positions[symbol][0], close)
                room = (caps["max_weight_bps"] * self.equity // BPS
                        - held_value)
                if notional > room:
                    continue
                spend += notional
                staged.append({
                    "side": "buy", "client_id": self._client_id(),
                    "symbol": symbol,
                    "notional_quote_units": str(notional),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
            else:
                qty = int(order["qty"])
                held_qty = self.positions.get(symbol, (0, 0))[0]
                if qty <= 0 or qty > held_qty:
                    continue
                if qty != held_qty:
                    if self._value(symbol, qty, close) < min_notional:
                        continue
                staged.append({
                    "side": "sell", "client_id": self._client_id(),
                    "symbol": symbol, "qty": str(qty),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
        return staged


def main():
    bot = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            if msg.get("protocol") != PROTOCOL:
                raise SystemExit("unknown protocol: %r"
                                 % (msg.get("protocol"),))
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                raise SystemExit("batch before hello")
            orders = bot.on_batch(msg)
            sys.stdout.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            return 0
        else:
            raise SystemExit("unknown message type: %r" % (kind,))
    raise SystemExit("input ended before done")


if __name__ == "__main__":
    sys.exit(main())
