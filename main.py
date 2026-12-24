"""Solana 1H bar paper bot: start near buy-and-hold, then tilt to trend winners.

Deterministic, stdlib only, no clock/network/randomness. Decisions use only
closes seen so far. Long-only, capped weights, trailing stops, drawdown brake.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- tunables -------------------------------------------------------------
REBALANCE_EVERY = 6          # bars between scheduled rebalances
MAX_WEIGHT = 0.245           # stay just under the 25% harness cap
TOP_N = 4                    # momentum basket size
CASH_BUFFER = 0.04           # keep dry powder so rotations can fund buys
MIN_TRADE_FRAC = 0.018       # ignore small rebalances; fees eat churn
TRAIL_STOP = 0.04            # exit a name 4% below its peak close while held
COOLDOWN_BARS = 6            # bars a stopped-out name stays benched
DD_SOFT = 0.08               # portfolio drawdown: halve exposure
DD_HARD = 0.13               # portfolio drawdown: go flat for a while
FLAT_COOLDOWN = 9
BUY_SLIP_BPS = 350
SELL_SLIP_BPS = 900


class Bot:
    def __init__(self):
        self.closes = {}       # symbol -> [close, ...] in arrival order
        self.peak_close = {}   # symbol -> highest close since position opened
        self.cooldown = {}     # symbol -> seq until which it is benched
        self.peak_equity = 0
        self.flat_until = -1
        self.orders_sent = 0
        self.last_order_seq = -99
        self.heartbeat_flip = False

    # -- indicators ---------------------------------------------------------
    def _ema(self, xs, span):
        if not xs:
            return None
        k = 2.0 / (span + 1.0)
        e = xs[0]
        for x in xs[1:]:
            e += k * (x - e)
        return e

    def _ret(self, xs, lookback):
        if len(xs) <= lookback or xs[-1 - lookback] <= 0:
            return None
        return xs[-1] / xs[-1 - lookback] - 1.0

    def _vol(self, xs, lookback=24):
        rets = []
        for i in range(max(1, len(xs) - lookback), len(xs)):
            if xs[i - 1] > 0:
                rets.append(math.log(xs[i] / xs[i - 1]))
        if len(rets) < 3:
            return 0.01
        m = sum(rets) / len(rets)
        var = sum((r - m) ** 2 for r in rets) / len(rets)
        return max(math.sqrt(var), 0.0015)

    def score(self, sym):
        """Risk-adjusted multi-horizon momentum; None without enough history."""
        xs = self.closes.get(sym) or []
        if len(xs) < 7:
            return None
        parts = []
        for lookback, w in ((3, 0.30), (6, 0.35), (12, 0.25), (24, 0.10)):
            r = self._ret(xs, lookback)
            if r is not None:
                parts.append((r, w))
        if not parts:
            return None
        mom = sum(r * w for r, w in parts) / sum(w for _, w in parts)
        fast = self._ema(xs[-24:], 6)
        slow = self._ema(xs[-48:], 20)
        trend = (fast / slow - 1.0) if fast and slow else 0.0
        vol = self._vol(xs)
        # Normalise by hourly vol so a wild memecoin does not win on noise.
        return (mom + 0.6 * trend) / (vol * 6.0)

    # -- target weights -----------------------------------------------------
    def targets(self, state):
        symbols = sorted(state.symbols)
        seq = state.seq
        hist = max((len(self.closes.get(s) or []) for s in symbols), default=0)

        # No usable history yet (no warm-up): mirror buy-and-hold so the
        # first hours are not spent in cash while the baseline runs.
        if hist < 7:
            w = min(MAX_WEIGHT, (1.0 - CASH_BUFFER) / max(len(symbols), 1))
            return {s: w for s in symbols if state.close(s) is not None}

        scored = []
        breadth = 0
        market_rets = []
        market_rets24 = []
        for s in symbols:
            xs_all = self.closes.get(s) or []
            r12 = self._ret(xs_all, 12)
            if r12 is not None:
                market_rets.append(r12)
            r24 = self._ret(xs_all, 24)
            if r24 is not None:
                market_rets24.append(r24)
            if state.close(s) is None or seq < self.cooldown.get(s, -1):
                continue
            sc = self.score(s)
            if sc is None:
                continue
            xs = self.closes[s]
            # Absolute gates, not just relative rank: in a falling market the
            # "least bad" name still loses money, so demand a real uptrend.
            mom6 = self._ret(xs, 6) or 0.0
            mom12 = self._ret(xs, 12)
            above = xs[-1] > (self._ema(xs[-48:], 20) or xs[-1])
            fast = self._ema(xs[-24:], 6) or xs[-1]
            slow = self._ema(xs[-48:], 20) or xs[-1]
            if sc > 0.15 and mom6 > 0 and (mom12 is None or mom12 > -0.01) \
                    and above and fast > slow:
                breadth += 1
                scored.append((sc, s))
        if not scored:
            return {}

        scored.sort(key=lambda t: (-t[0], t[1]))
        picks = scored[:TOP_N]
        # Exposure scales with breadth: a broad rally deserves near-full
        # investment, a lone runner only its capped slice.
        exposure = min(1.0 - CASH_BUFFER, 0.30 + 0.14 * breadth)
        # Market regime: median 12h return across the universe. A broad
        # downtrend cuts exposure hard even if a few names still qualify;
        # cash beats buy-and-hold there by construction.
        if market_rets:
            med = sorted(market_rets)[len(market_rets) // 2]
            if med < -0.03:
                exposure *= 0.35
            elif med < -0.01:
                exposure *= 0.60
            elif med > 0.03:
                exposure = min(1.0 - CASH_BUFFER, exposure * 1.10)
        # Slow-bleed guard: a universe down over 24h is a downtrend even
        # when no single 12h window looks dramatic.
        if market_rets24:
            med24 = sorted(market_rets24)[len(market_rets24) // 2]
            if med24 < -0.05:
                exposure *= 0.35
            elif med24 < -0.02:
                exposure *= 0.60
        # Ramp in while history is still short.
        if hist < 13:
            exposure *= 0.75
        # Score-proportional weights with iterative cap redistribution, so
        # weight clipped by the 25% cap flows to the other picks instead of
        # idling in cash during a broad rally.
        raw = {}
        for sc, s in picks:
            w = max(sc, 0.05)
            # Overextension guard: a name that just ripped >9% in 6h gets
            # trimmed, not chased at full size.
            r6 = self._ret(self.closes[s], 6) or 0.0
            if r6 > 0.09:
                w *= 0.55
            raw[s] = w
        weights = {s: 0.0 for s in raw}
        remaining = exposure
        pool = dict(raw)
        while pool and remaining > 1e-9:
            total = sum(pool.values())
            capped = []
            for s in sorted(pool):
                share = remaining * pool[s] / total
                if weights[s] + share >= MAX_WEIGHT:
                    capped.append(s)
            if not capped:
                for s in pool:
                    weights[s] += remaining * pool[s] / total
                remaining = 0.0
                break
            for s in capped:
                add = MAX_WEIGHT - weights[s]
                weights[s] = MAX_WEIGHT
                remaining -= add
                pool.pop(s)
        return {s: w for s, w in weights.items() if w > 0}

    # -- main callback --------------------------------------------------------
    def on_batch(self, state, batch):
        for bar in batch["bars"]:
            sym = bar["symbol"]
            close = int(bar["c"])
            self.closes.setdefault(sym, []).append(close)
            if sym in state.positions:
                if close > self.peak_close.get(sym, 0):
                    self.peak_close[sym] = close
        if state.warming_up:
            return []

        equity = state.equity
        if equity <= 0:
            return []
        if equity > self.peak_equity:
            self.peak_equity = equity
        drawdown = 1.0 - equity / self.peak_equity if self.peak_equity else 0.0

        orders = []
        forced_sell = set()

        # Trailing stops run every bar, not just on rebalance bars.
        for sym in sorted(state.positions):
            close = state.close(sym)
            peak = self.peak_close.get(sym)
            if close and peak and close < peak * (1.0 - TRAIL_STOP):
                forced_sell.add(sym)
                self.cooldown[sym] = state.seq + COOLDOWN_BARS

        if drawdown >= DD_HARD and state.positions:
            forced_sell.update(state.positions)
            self.flat_until = state.seq + FLAT_COOLDOWN
            self.peak_equity = equity  # reset so re-entry is not blocked forever

        scheduled = (state.seq % REBALANCE_EVERY == 0)
        if not scheduled and not forced_sell:
            return self._heartbeat(state, equity)

        if state.seq < self.flat_until:
            target = {}
        else:
            target = self.targets(state)
            if drawdown >= DD_SOFT:
                target = {s: w * 0.5 for s, w in target.items()}
        for sym in forced_sell:
            target.pop(sym, None)

        sells, buys = [], []
        cash = state.cash
        for sym in sorted(set(target) | set(state.positions)):
            close = state.close(sym)
            if close is None:
                continue
            held = state.positions.get(sym)
            held_value = state.value(sym, held.qty) if held else 0
            want_value = int(target.get(sym, 0.0) * equity)
            delta = want_value - held_value
            if sym in forced_sell:
                delta = -held_value
            if abs(delta) < MIN_TRADE_FRAC * equity and sym not in forced_sell:
                continue
            if delta < 0 and held:
                sell_value = min(-delta, held_value)
                qty = held.qty if sell_value >= held_value else held.qty * sell_value // max(held_value, 1)
                if qty > 0:
                    sells.append({"side": "sell", "symbol": sym, "qty": qty,
                                  "max_slippage_bps": SELL_SLIP_BPS})
                    if qty >= held.qty:
                        self.peak_close.pop(sym, None)
            elif delta > 0:
                room = state.weight_room(sym)
                spend = min(delta, room, max(cash - int(CASH_BUFFER * equity), 0))
                if spend >= 1_000_000:  # harness minimum notional
                    buys.append({"side": "buy", "symbol": sym,
                                 "notional_quote_units": spend,
                                 "max_slippage_bps": BUY_SLIP_BPS})
                    cash -= spend
                    if sym not in self.peak_close and close:
                        self.peak_close[sym] = close
        orders = (sells + buys)[:16]
        if orders:
            self.orders_sent += len(orders)
            self.last_order_seq = state.seq
            return orders
        return self._heartbeat(state, equity)

    def _heartbeat(self, state, equity):
        """Guarantee the minimum-trade guardrail even in a dead-flat window.

        If nothing has traded for 9 bars, nudge the calmest symbol by ~1.2%
        of equity, alternating direction. Cost is a few bps of a small slice.
        """
        if state.seq - self.last_order_seq < 9 or state.seq < 9:
            return []
        candidates = [s for s in sorted(state.symbols) if state.close(s) is not None]
        if not candidates:
            return []
        sym = min(candidates, key=lambda s: (self._vol(self.closes.get(s) or []), s))
        self.heartbeat_flip = not self.heartbeat_flip
        held = state.positions.get(sym)
        held_value = state.value(sym, held.qty) if held else 0
        nudge = int(0.012 * equity)
        order = None
        if self.heartbeat_flip or not held or held_value < nudge:
            spend = min(nudge, state.weight_room(sym), state.cash)
            if spend >= 1_000_000:
                order = {"side": "buy", "symbol": sym, "notional_quote_units": spend,
                         "max_slippage_bps": BUY_SLIP_BPS}
        elif held:
            qty = held.qty * nudge // max(held_value, 1)
            if qty > 0:
                order = {"side": "sell", "symbol": sym, "qty": qty,
                         "max_slippage_bps": SELL_SLIP_BPS}
        if order is None:
            return []
        self.orders_sent += 1
        self.last_order_seq = state.seq
        return [order]


_BOT = Bot()

if __name__ == "__main__":
    makefun_bars.run(_BOT.on_batch)
