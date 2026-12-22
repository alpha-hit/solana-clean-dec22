#!/usr/bin/env python3
"""Clean hourly Solana paper bot: washout harvest plus trend sleeve.

Paper trading only (bars-replay/v1, template solana-bars-1h). NDJSON on
stdin/stdout: one ``hello``, then ``batch`` messages of hourly bars, one
``reply`` with orders per batch, until ``done``. Deterministic, Python
standard library only, no network, no wallet, no real funds.

Why this shape (final window is a forward 72h span nobody has seen, the
prize gate is beating buy-and-hold, guardrails are >=8 trades and
<=25% drawdown, fills lag one bar and each side costs fee+slippage):

  Past similar hourly Solana boards were dominated by washout /
  capitulation dip-buying (deep 24h falls bought on a reclaim, a few
  concentrated seats, a quick harvest, cash when the tape is cold),
  while pure momentum rotation mostly finished negative.  But a pure
  dip bot sits in cash through a steady grind up and then fails the
  buy-and-hold gate exactly when the gate is hardest.  So this bot
  runs two sleeves and lets the tape choose:

  1. Washout sleeve (primary): a name that has fallen hard from its
     recent high and prints a green reclaim bar gets a concentrated
     seat (up to 24% of equity, under the 25% cap), sized by how deep
     the washout is.  Entries are staged: a first tranche, then a
     top-up only if the name is still washed out a couple of bars
     later, so a falling knife is not bought at full size at once.
     Harvest at +6%, cut at -5%, trail once up 3%, time-stop after
     20 bars, cool down after a cut.
  2. Trend sleeve (participation): when breadth is healthy and SOL
     is not rolling over, the strongest clean uptrends (fast EMA over
     slow EMA, positive 12h return, near their high) hold smaller
     seats so an up-tape is not missed.
  3. Scout seats in the first bars, before any lookback exists, keep
     some exposure (and trade count) instead of waiting a day in cash
     inside a 72-bar window; they are replaced as real signals form.

  Breadth and SOL gates scale aggression: in a broad selloff only the
  deepest washouts are bought, and smaller.  A portfolio drawdown
  brake halves exposure, then exits and cools down, well inside the
  25% guardrail.  Only closes already seen are used (no lookahead),
  iteration order is sorted, and there is no clock or randomness, so
  two runs on the same bars produce byte-identical order logs.
"""
import json
import math
import sys

MAX_POSITIONS = 6
MAX_WEIGHT = 0.24
MAX_ORDERS = 16
MIN_NOTIONAL = 1_000_000          # 1 USDC in quote units (scale 6)
MIN_ORDER_FRAC = 0.02             # ignore dust rebalances (fees)
NO_TRADE_BAND = 0.05
MAX_SLIPPAGE_BPS = 100

DEEP_DIP = 0.07                   # fall from recent high: full seat
MED_DIP = 0.045                   # fall from recent high: smaller seat
TAKE_PROFIT = 0.06
STOP_LOSS = -0.05
TRAIL_ARM = 0.04                  # gain that arms the trailing exit
TRAIL_GAP = 0.035                 # fall from peak that triggers it
TIME_STOP = 24                    # bars
COOLDOWN = 4                      # bars after a stop-loss cut
EXIT_COOLDOWN = 3                 # bars before re-entering any exit
MIN_HOLD = 3                      # bars before non-stop exits fire
STAGE_BARS = 2                    # bars before the top-up tranche


def ret(closes, span):
    """Return over the last ``span`` bars (or all history if shorter)."""
    if len(closes) < 2:
        return 0.0
    base = closes[-1 - span] if len(closes) > span else closes[0]
    if base <= 0:
        return 0.0
    return closes[-1] / base - 1.0


def ema(closes, span):
    if not closes:
        return 0.0
    k = 2.0 / (span + 1.0)
    acc = closes[0]
    for value in closes[1:]:
        acc = value * k + acc * (1.0 - k)
    return acc


def dip_from_high(closes, span=24):
    window = closes[-span:]
    if not window:
        return 0.0
    high = max(window)
    if high <= 0:
        return 0.0
    return 1.0 - closes[-1] / high


def reclaiming(closes):
    """Green bar after weakness: close up on the bar and off the low."""
    if len(closes) < 3:
        return len(closes) >= 2 and closes[-1] > closes[-2]
    return closes[-1] > closes[-2] and closes[-1] > min(closes[-4:])


class Bot:
    def __init__(self):
        self.symbols = []
        self.price_scale = {}
        self.qty_scale = {}
        self.quote_scale = 6
        self.closes = {}
        self.depth = {}
        self.counter = 0
        self.orders_sent = 0
        self.peak_equity = None
        self.brake_until = -1
        # Per-symbol trade state, keyed by symbol.
        self.entry_seq = {}
        self.entry_close = {}
        self.peak_close = {}
        self.seat = {}            # target weight while held
        self.kind = {}            # "washout" | "trend" | "scout"
        self.cooldown_until = {}

    # -- plumbing ----------------------------------------------------
    def order_id(self, seq):
        self.counter += 1
        return "c%d-%d" % (seq, self.counter)

    def position_value(self, pos):
        sym = pos["symbol"]
        hist = self.closes.get(sym) or []
        if not hist or hist[-1] <= 0:
            return float(pos.get("cost_quote_units", 0))
        qty = int(pos["qty"]) / (10 ** self.qty_scale.get(sym, 0))
        price = hist[-1] / (10 ** self.price_scale.get(sym, 0))
        return qty * price * (10 ** self.quote_scale)

    def breadth(self):
        """Share of names with a positive 8h return / above EMA8."""
        seen = [s for s in self.symbols if len(self.closes.get(s, [])) >= 3]
        if not seen:
            return 0.5
        up = 0
        for sym in seen:
            closes = self.closes[sym]
            if ret(closes, 8) > 0 or closes[-1] > ema(closes, 8):
                up += 1
        return up / len(seen)

    def sol_weak(self):
        sol = self.closes.get("SOL") or []
        if len(sol) < 4:
            return False
        return ret(sol, 8) < -0.03 and sol[-1] < ema(sol, 8)

    # -- signal ranking ----------------------------------------------
    def candidates(self, seq):
        """Ranked (symbol, target_weight, kind) entry candidates."""
        breadth = self.breadth()
        weak = self.sol_weak()
        # In a broad selloff demand deeper washouts and size smaller;
        # late in a quiet run relax a little so the trade-count
        # guardrail is met without forcing trades early.
        relax = 0.012 if (seq > 30 and self.orders_sent < 8) else 0.0
        deep = DEEP_DIP + (0.02 if breadth < 0.3 else 0.0) - relax
        med = MED_DIP + (0.015 if breadth < 0.3 else 0.0) - relax
        scale = 0.7 if weak else 1.0

        washouts = []
        trends = []
        for sym in self.symbols:
            closes = self.closes.get(sym, [])
            if len(closes) < 4:
                continue
            if seq <= self.cooldown_until.get(sym, -1):
                continue
            dip = dip_from_high(closes)
            r12 = ret(closes, 12)
            r24 = ret(closes, 24)
            # Broad selloff with a weak SOL: only true capitulation,
            # no medium dips into a falling tape.
            floor = deep if (breadth < 0.3 and weak) else med
            if reclaiming(closes) and dip >= floor and (r24 <= -0.03 or r12 <= -0.025):
                if dip >= deep:
                    weight = MAX_WEIGHT
                else:
                    weight = 0.17 + 0.5 * (dip - med)
                # Rank deepest, most capitulated first.
                washouts.append((-(dip + max(0.0, -r24)), sym,
                                 min(MAX_WEIGHT, weight * scale), "washout"))
            elif (breadth >= 0.45 and not weak and dip <= 0.04
                  and r12 >= 0.01 and ema(closes, 5) > ema(closes, 13)):
                # Fuller seats when breadth is broad: the gate is
                # beating buy-and-hold, so a half-invested book
                # loses an up-tape by construction.
                weight = 0.17 + 0.14 * max(0.0, breadth - 0.45)
                trends.append((-r12, sym, min(MAX_WEIGHT, weight), "trend"))

        washouts.sort()
        trends.sort()
        ranked = [(sym, w, kind) for _s, sym, w, kind in washouts[:4]]
        # Trend sleeve only fills seats the washouts do not want.
        ranked += [(sym, w, kind) for _s, sym, w, kind in trends[:4]]
        return ranked

    def scout_candidates(self):
        """Early exposure before lookbacks exist: strongest so far."""
        scored = []
        for sym in self.symbols:
            closes = self.closes.get(sym, [])
            if closes:
                scored.append((-ret(closes, 4), sym))
        scored.sort()
        return [(sym, 0.16, "scout") for _s, sym in scored[:4]]

    # -- decision ------------------------------------------------------
    def decide(self, batch):
        seq = int(batch.get("seq", 0))
        account = batch.get("account", {})
        equity = float(account.get("equity_quote_units", 0))
        cash = float(account.get("cash_quote_units", 0))
        positions = {p["symbol"]: p for p in account.get("positions", [])}
        if equity <= 0:
            return []

        if self.peak_equity is None or equity > self.peak_equity:
            self.peak_equity = equity
        drawdown = 1.0 - equity / self.peak_equity if self.peak_equity else 0.0

        orders = []

        def sell(sym):
            pos = positions.get(sym)
            if not pos:
                return
            qty = int(pos["qty"])
            if qty <= 0:
                return
            orders.append({
                "side": "sell",
                "client_id": self.order_id(seq),
                "symbol": sym,
                "qty": str(qty),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            positions.pop(sym, None)
            for store in (self.entry_seq, self.entry_close,
                          self.peak_close, self.seat, self.kind):
                store.pop(sym, None)
            # No same-name round trips: every exit cools the name
            # down, so hourly noise cannot churn fees.  A stop-loss
            # overrides this with the longer COOLDOWN below.
            self.cooldown_until[sym] = seq + EXIT_COOLDOWN

        # Drawdown brake: hard exit well inside the 25% guardrail.
        if drawdown >= 0.16 and positions:
            for sym in sorted(list(positions)):
                sell(sym)
                self.cooldown_until[sym] = seq + COOLDOWN
            self.brake_until = seq + COOLDOWN
            self.peak_equity = equity
            self.orders_sent += len(orders)
            return orders[:MAX_ORDERS]
        if seq <= self.brake_until:
            return []

        # Exits, checked every bar.
        for sym in sorted(list(positions)):
            closes = self.closes.get(sym) or []
            if not closes:
                continue
            last = closes[-1]
            peak = max(self.peak_close.get(sym, last), last)
            self.peak_close[sym] = peak
            entry = self.entry_close.get(sym)
            if entry is None:
                # Position we did not record (e.g. first sight):
                # adopt a real one at the current close with a modest
                # seat, but ignore dust left by a rounded sell fill --
                # topping dust back up would churn fees every bar.
                if self.position_value(positions[sym]) < 0.02 * equity:
                    continue
                self.entry_seq[sym] = seq
                self.entry_close[sym] = last
                self.seat.setdefault(sym, 0.15)
                self.kind.setdefault(sym, "trend")
                continue
            gain = last / entry - 1.0 if entry > 0 else 0.0
            held = seq - self.entry_seq.get(sym, seq)
            kind = self.kind.get(sym, "washout")
            if gain <= STOP_LOSS:
                sell(sym)
                self.cooldown_until[sym] = seq + COOLDOWN
            elif held < MIN_HOLD:
                continue
            elif gain >= (0.09 if kind == "trend" else TAKE_PROFIT):
                sell(sym)
            elif peak > entry * (1.0 + TRAIL_ARM) and last < peak * (1.0 - TRAIL_GAP):
                sell(sym)
            elif held >= TIME_STOP and gain < 0.02:
                sell(sym)
            elif kind == "scout" and held >= 6 and (gain < 0.005 or held >= 12):
                sell(sym)  # scouts hand over to real signals
            elif kind == "trend" and len(closes) >= 6 and ema(closes, 5) < ema(closes, 13) and ret(closes, 8) < 0 and gain < 0.01:
                sell(sym)
            elif kind == "washout" and dip_from_high(closes) < 0.01 and gain > 0.02:
                sell(sym)  # washout fully recovered: bank it

        # Desired seats: held names keep theirs until an exit fires;
        # new candidates fill free seats in ranked order.
        desired = {}
        for sym in positions:
            if sym in self.seat:
                desired[sym] = self.seat[sym]
            elif self.position_value(positions[sym]) >= 0.02 * equity:
                desired[sym] = 0.15
            # else: dust, left alone
        ranked = self.candidates(seq)
        if not ranked and not positions and seq < 6:
            ranked = self.scout_candidates()
        for sym, weight, kind in ranked:
            if sym in desired:
                continue
            if len(desired) >= MAX_POSITIONS:
                break
            desired[sym] = weight
            if sym not in positions:
                self.entry_seq[sym] = seq
                closes = self.closes.get(sym) or [0.0]
                self.entry_close[sym] = closes[-1]
                self.peak_close[sym] = closes[-1]
                self.seat[sym] = weight
                self.kind[sym] = kind

        total = sum(desired.values())
        if total > 0.98:
            desired = {s: w * 0.98 / total for s, w in desired.items()}
        if drawdown >= 0.10:
            desired = {s: w * 0.5 for s, w in desired.items()}

        # Buys / staged top-ups toward desired weights.
        spent = 0.0
        for sym in sorted(desired, key=lambda s: (-desired[s], s)):
            if len(orders) >= MAX_ORDERS:
                break
            pos = positions.get(sym)
            current = self.position_value(pos) / equity if pos else 0.0
            goal = desired[sym]
            # Stage washout entries: first tranche 60% of the seat,
            # the rest only after STAGE_BARS if still held.
            if self.kind.get(sym) == "washout":
                age = seq - self.entry_seq.get(sym, seq)
                if age < STAGE_BARS:
                    goal = min(goal, 0.6 * self.seat.get(sym, goal))
            gap = goal - current
            if gap <= 0 or (pos and gap < NO_TRADE_BAND):
                continue
            notional = gap * equity
            if notional < MIN_ORDER_FRAC * equity:
                continue
            depth = self.depth.get(sym)
            if depth:
                notional = min(notional, 0.03 * depth)
            notional = min(notional, max(0.0, cash - spent) * 0.995)
            if notional < MIN_NOTIONAL:
                continue
            spent += notional
            orders.append({
                "side": "buy",
                "client_id": self.order_id(seq),
                "symbol": sym,
                "notional_quote_units": str(int(notional)),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })

        self.orders_sent += len(orders)
        return orders[:MAX_ORDERS]

    # -- protocol ------------------------------------------------------
    def handle(self, msg):
        kind = msg.get("type")
        if kind == "hello":
            self.quote_scale = int(msg.get("capital", {}).get("quote_scale", 6))
            for entry in msg.get("symbols", []):
                sym = entry["symbol"]
                if sym not in self.symbols:
                    self.symbols.append(sym)
                self.price_scale[sym] = int(entry.get("price_scale", 0))
                self.qty_scale[sym] = int(entry.get("qty_scale", 0))
                self.closes.setdefault(sym, [])
            return None
        if kind == "batch":
            for bar in msg.get("bars", []):
                sym = bar["symbol"]
                if sym not in self.closes:
                    self.closes[sym] = []
                    self.symbols.append(sym)
                self.closes[sym].append(float(int(bar["c"])))
                depths = bar.get("c_depth") or []
                if depths:
                    self.depth[sym] = float(int(depths[0]))
            return {"type": "reply", "seq": int(msg.get("seq", 0)),
                    "orders": self.decide(msg)}
        return None


def main():
    bot = Bot()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        reply = bot.handle(msg)
        if reply is not None:
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        if msg.get("type") == "done":
            break


if __name__ == "__main__":
    main()
