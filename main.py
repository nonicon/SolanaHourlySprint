"""SolanaHourlySprint: an hourly long-only paper-trading bot for Solana assets.

Strategy summary
----------------
The final window is only three days of hourly bars with no warm-up history,
so the bot cannot wait for a long lookback before taking any exposure: it
starts half-invested and equal-weight across the whole universe on the
first tradable bar: the cash reserve cushions an opening sell-off and
funds the first rotation buys without waiting for sell proceeds. It first
rotates toward relative strength at bar 8, then every twelve bars. Each
asset is scored on multi-horizon momentum (6, 12 and 24 hour returns),
distance above a 12-hour exponential average, and a penalty for realised
volatility, so a calm steady climber outranks a violent spike. The four
best assets with a positive score are held with rank-based weights; total
exposure scales with market breadth (the share of assets scoring positive),
so a broad sell-off parks capital in cash instead of forcing it into the
least-bad coin. A deadband suppresses cosmetic rebalancing, because every
round trip pays fees plus slippage. Between rebalances, a trailing stop
exits a position that has fallen 6% from its best close since entry while
its 12-hour momentum is negative.

Execution notes
---------------
Orders decided on one bar fill at the next bar's open, and a sell's
proceeds never fund a buy in the same reply. The bot therefore sends sells
(and any buys its existing cash already covers) on the rebalance bar and
queues the remaining buys for the following bar, when the proceeds have
landed. Everything is deterministic: no clock, no randomness, no network,
standard library only, and ties break on the symbol name.
"""

import math
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# Rebalance cadence in bars. Twelve hours balances signal freshness against
# the 15 bps round-trip cost (10 bps fee plus 5 bps modelled slippage).
REBALANCE_EVERY = 12
# First rotation, as soon as a 6-hour momentum reading exists with a bar to
# spare. Waiting a full day before reacting leaves the initial equal-weight
# book fully exposed to exactly the sell-off the rotation exists to dodge.
FIRST_REBALANCE = 8
# Share of capital deployed in the opening equal-weight book. The reserve
# both cushions an opening sell-off and funds rotation buys immediately,
# without waiting a bar for sell proceeds to land.
INITIAL_EXPOSURE = 0.50
# How many of the strongest assets to hold after a rotation.
HOLD_COUNT = 4
# Rank weights for the held assets, strongest first, before exposure scaling.
RANK_WEIGHTS = (0.34, 0.28, 0.22, 0.16)
# Per-asset weight ceiling, kept just under the harness cap of 25%.
MAX_WEIGHT = 0.24
# Weight changes smaller than this fraction of equity are not traded.
DEADBAND = 0.035
# Exposure floor when no asset scores positive: hold a little of the
# strongest names rather than sitting entirely in cash for days.
MIN_EXPOSURE = 0.25
# Trailing stop: exit after this fall from the best close since entry,
# provided 12-hour momentum is also negative.
TRAILING_STOP = 0.06
# Wide slippage bound: the fill price is the next open whatever bound is
# set, so a tight bound only risks a rejected order and a missed rotation.
MAX_SLIPPAGE_BPS = 1000


class Sprint:
    """Stateful strategy object driven one batch at a time by the shim."""

    def __init__(self):
        self.closes = {}          # symbol -> list of float closes, oldest first
        self.started = False      # initial equal-weight buys have been sent
        self.pending_buys = {}    # symbol -> target weight, to buy next bar
        self.peak_close = {}      # symbol -> best close since the position opened
        self.stopped_out = set()  # symbols barred from rebuy until next rotation
        self.orders_sent = 0

    # -- market data helpers -------------------------------------------------

    def record(self, state, batch):
        """Append this batch's closes to the per-symbol history."""
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            scale = state.symbols[symbol]["price_scale"]
            price = int(bar["c"]) / (10 ** scale)
            if price > 0:
                self.closes.setdefault(symbol, []).append(price)

    def history(self, symbol):
        return self.closes.get(symbol, [])

    @staticmethod
    def roc(closes, bars):
        """Return over the last `bars` closes, or 0 without enough history."""
        if len(closes) <= bars or closes[-1 - bars] <= 0:
            return 0.0
        return closes[-1] / closes[-1 - bars] - 1.0

    @staticmethod
    def ema_gap(closes, span=12):
        """Latest close relative to its exponential moving average."""
        if not closes:
            return 0.0
        alpha = 2.0 / (span + 1.0)
        ema = closes[0]
        for price in closes[-span:]:
            ema += alpha * (price - ema)
        return closes[-1] / ema - 1.0 if ema > 0 else 0.0

    @staticmethod
    def volatility(closes, span=12):
        """Standard deviation of the last `span` hourly log returns."""
        window = closes[-(span + 1):]
        if len(window) < 4:
            return 0.01
        returns = [math.log(window[i] / window[i - 1]) for i in range(1, len(window))]
        return statistics.pstdev(returns) if len(returns) > 1 else 0.01

    def score(self, symbol):
        """Multi-horizon momentum score, damped for volatility."""
        closes = self.history(symbol)
        if len(closes) < 7:
            return None
        momentum = (
            0.45 * self.roc(closes, 6)
            + 0.35 * self.roc(closes, 12)
            + 0.20 * self.roc(closes, 24)
            + 0.30 * self.ema_gap(closes)
        )
        # A very volatile asset must show proportionally more momentum to
        # earn the same rank; the divisor is gentle so calm assets do not
        # win by default in a strong broad rally.
        return momentum / (1.0 + 8.0 * self.volatility(closes))

    # -- order construction --------------------------------------------------

    def buy_order(self, state, symbol, amount):
        """A buy order dict, or None if the amount is not worth sending."""
        minimum = int(state.hello["fees"]["min_notional_quote_units"])
        amount = min(int(amount), state.cash, state.weight_room(symbol))
        if amount < minimum or amount <= 0:
            return None
        return {
            "side": "buy",
            "symbol": symbol,
            "notional_quote_units": amount,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def sell_order(self, state, symbol, fraction=1.0):
        """A sell order for a fraction of the held quantity, or None."""
        holding = state.positions.get(symbol)
        if holding is None or holding.qty <= 0:
            return None
        qty = int(holding.qty * fraction)
        if qty <= 0:
            return None
        value = state.value(symbol, qty)
        minimum = int(state.hello["fees"]["min_notional_quote_units"])
        # A full exit is always sent, even if the stub is small; a partial
        # trim below the minimum notional would only be rejected.
        if fraction < 1.0 and value < minimum:
            return None
        return {
            "side": "sell",
            "symbol": symbol,
            "qty": qty,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def current_weight(self, state, symbol):
        holding = state.positions.get(symbol)
        if holding is None or state.equity <= 0:
            return 0.0
        return state.value(symbol, holding.qty) / state.equity

    # -- decision steps ------------------------------------------------------

    def initial_buys(self, state):
        """Equal-weight entry across every priced symbol on the first bar."""
        priced = sorted(
            symbol for symbol in state.symbols if state.close(symbol) is not None
        )
        if not priced:
            return []
        caps = state.hello["caps"]
        count = min(len(priced), caps["max_open_positions"], caps["max_orders_per_bar"])
        priced = priced[:count]
        slice_amount = min(
            int(state.cash * INITIAL_EXPOSURE) // count,
            state.weight_room(priced[0]),
        )
        orders = []
        for symbol in priced:
            order = self.buy_order(state, symbol, slice_amount)
            if order is not None:
                orders.append(order)
                self.peak_close[symbol] = self.history(symbol)[-1]
        if orders:
            self.started = True
        return orders

    def target_weights(self, state):
        """Desired portfolio weights from the current momentum ranking."""
        scored = []
        for symbol in sorted(state.symbols):
            value = self.score(symbol)
            if value is not None:
                scored.append((symbol, value))
        if not scored:
            return {}
        scored.sort(key=lambda item: (-item[1], item[0]))
        positive = [item for item in scored if item[1] > 0]
        breadth = len(positive) / len(scored)
        if positive:
            chosen = positive[:HOLD_COUNT]
            exposure = 0.30 + 0.70 * breadth
        else:
            # Nothing is trending up: keep a small stake in the two least
            # weak assets so a sharp reversal is not missed entirely.
            chosen = scored[:2]
            exposure = MIN_EXPOSURE
        weights = {}
        for rank, (symbol, _value) in enumerate(chosen):
            base = RANK_WEIGHTS[min(rank, len(RANK_WEIGHTS) - 1)]
            weights[symbol] = min(MAX_WEIGHT, base * exposure / max(
                sum(RANK_WEIGHTS[:len(chosen)]), 0.01) * sum(RANK_WEIGHTS[:len(chosen)]))
        # Normalise so the weights sum to the intended exposure, then cap.
        total = sum(weights.values())
        if total > 0:
            for symbol in weights:
                weights[symbol] = min(MAX_WEIGHT, weights[symbol] * exposure / total)
        return weights

    def rebalance(self, state, force=False):
        """Rotate toward the target weights; queue unfunded buys for next bar."""
        targets = self.target_weights(state)
        if not targets:
            return []
        self.stopped_out.clear()
        orders = []
        buys_wanted = {}
        for symbol in sorted(state.symbols):
            target = targets.get(symbol, 0.0)
            current = self.current_weight(state, symbol)
            if not force and abs(target - current) < DEADBAND and target > 0:
                continue
            if target < current:
                if target <= 0.005:
                    order = self.sell_order(state, symbol, 1.0)
                else:
                    order = self.sell_order(
                        state, symbol, (current - target) / current)
                if order is not None:
                    orders.append(order)
            elif target > current:
                buys_wanted[symbol] = target
        # Buys the existing cash already covers go now; the rest wait one
        # bar for the sell proceeds, which cannot fund a same-reply buy.
        cash_left = state.cash
        for symbol in sorted(buys_wanted, key=lambda s: -buys_wanted[s]):
            wanted = int(buys_wanted[symbol] * state.equity) - state.value(
                symbol, state.positions[symbol].qty if symbol in state.positions else 0)
            spend = min(wanted, int(cash_left * 0.99))
            order = self.buy_order(state, symbol, spend)
            if order is not None:
                orders.append(order)
                cash_left -= order["notional_quote_units"]
                if wanted - order["notional_quote_units"] > state.equity * DEADBAND:
                    self.pending_buys[symbol] = buys_wanted[symbol]
                if self.history(symbol):
                    self.peak_close[symbol] = self.history(symbol)[-1]
            else:
                self.pending_buys[symbol] = buys_wanted[symbol]
        return orders

    def execute_pending(self, state):
        """Buy queued target weights now that sell proceeds have landed."""
        orders = []
        cash_left = state.cash
        for symbol in sorted(self.pending_buys, key=lambda s: -self.pending_buys[s]):
            if symbol in self.stopped_out:
                continue
            held = state.positions[symbol].qty if symbol in state.positions else 0
            wanted = int(self.pending_buys[symbol] * state.equity) - state.value(symbol, held)
            if wanted <= state.equity * DEADBAND:
                continue
            order = self.buy_order(state, symbol, min(wanted, int(cash_left * 0.99)))
            if order is not None:
                orders.append(order)
                cash_left -= order["notional_quote_units"]
                if self.history(symbol):
                    self.peak_close[symbol] = self.history(symbol)[-1]
        self.pending_buys = {}
        return orders

    def trailing_stops(self, state):
        """Exit positions that broke down from their peak with weak momentum."""
        orders = []
        for symbol in sorted(state.positions):
            closes = self.history(symbol)
            if not closes:
                continue
            peak = max(self.peak_close.get(symbol, closes[-1]), closes[-1])
            self.peak_close[symbol] = peak
            if closes[-1] < peak * (1.0 - TRAILING_STOP) and self.roc(closes, 12) < 0:
                order = self.sell_order(state, symbol, 1.0)
                if order is not None:
                    orders.append(order)
                    self.stopped_out.add(symbol)
                    self.pending_buys.pop(symbol, None)
        return orders

    # -- main callback -------------------------------------------------------

    def on_batch(self, state, batch):
        self.record(state, batch)
        if state.warming_up:
            return []
        rel = state.seq - state.warmup_bars
        orders = []
        if not self.started:
            orders = self.initial_buys(state)
        elif self.pending_buys:
            orders = self.execute_pending(state)
            orders += self.trailing_stops(state)
        elif rel >= FIRST_REBALANCE and (rel - FIRST_REBALANCE) % REBALANCE_EVERY == 0:
            # The guardrail needs at least eight trades; if rotations so
            # far were all inside the deadband, force one real rebalance.
            force = rel >= 24 and self.orders_sent < 8
            orders = self.rebalance(state, force=force)
        else:
            orders = self.trailing_stops(state)
        cap = state.hello["caps"]["max_orders_per_bar"]
        orders = orders[:cap]
        self.orders_sent += len(orders)
        return orders


def main():
    sprint = Sprint()
    makefun_bars.run(sprint.on_batch)


if __name__ == "__main__":
    main()
