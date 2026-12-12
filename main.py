#!/usr/bin/env python3
"""
Senja Momentum — a selective Pump.fun paper-trading bot.

Wire protocol: agent-fun/replay/v2, newline-delimited JSON. The harness
sends one ``hello`` (capital, caps, fees, latency), then one ``batch``
per slot carrying events (CreateEvent / TradeEvent / CompleteEvent),
marks, fills and the account, and finally ``done``. The bot answers
every batch with exactly one reply echoing the batch seq, holding its
orders: a buy names ``quote_lamports`` to spend, a sell names
``token_amount`` to dispose of, both with ``max_slippage_bps``. All of
that framing lives in the vendored SDK shim (vendor/makefun_bot.py);
this file only decides, per batch, which orders to place.

Strategy in one paragraph: most fresh Pump.fun coins die, so cash is
the default position and this bot is picky. It never snipes the first
trades (those are bots and the dev). It only buys a coin after
momentum is confirmed by many independent buyers, a healthy buy share
of volume, a price already well above its birth price but not yet
vertical, and no sign that the move is already over (no deep drawdown
from the peak). Stakes are moderate, clamped to the harness size cap
(a slice of the curve's real quote reserves), and spread over at most
as many coins as the position cap allows. Exits are mechanical: a fast
stop-loss, staged take-profits, a trailing stop once a position has
doubled, a stall exit for coins that stop moving, and an immediate
exit on a rug-style crash. A coin that has been exited is never
re-bought. Fully deterministic: no clock, no randomness, no network.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL

# --------------------------------------------------------------------------
# Tunables (SOL-denominated where the name says so)
# --------------------------------------------------------------------------

BASE_STAKE_SOL = 0.35       # per entry (0.5 for the strongest setups)
STRONG_STAKE_SOL = 0.5
MIN_STAKE_SOL = 0.20        # size cap below this = real reserves too thin
MAX_DEPLOYED_SOL = 2.5      # most of the 10 SOL stays cash by design
CASH_BUFFER_SOL = 0.2
MAX_BUYS_PER_BATCH = 1
BUY_COOLDOWN_SLOTS = 1500    # ~10 min between entries; turnover is not free
BUY_SLIPPAGE_BPS = 3000     # latency is 2 slots; a failed tx costs more
SELL_SLIPPAGE_BPS = 5000    # exits must get out

# Entry gates
MIN_TRADES = 20             # let snipers/bots wash out first
MIN_BUYS = 14
MIN_TRADERS = 10            # distinct signers seen on the coin
MIN_BUY_SOL = 8.0           # real money must have shown up
MIN_BUY_SHARE = 0.74        # buy SOL / total SOL
MIN_RISE_FROM_BIRTH = 2.5   # price vs birth price
MAX_RISE_FROM_BIRTH = 5.0   # beyond this we are exit liquidity
MIN_RECENT_MOMENTUM = 1.15  # price vs ~10 trades ago
MAX_RECENT_SPIKE = 1.6      # price vs ~5 trades ago (don't chase vertical)
MAX_DRAWDOWN_FROM_PEAK = 0.15

# Exit gates
STOP_LOSS = 0.75            # sell all at -25% from entry
TAKE_PROFIT_1 = 1.8         # sell half
TAKE_PROFIT_2 = 4.0         # sell half of what remains
TRAIL_ARM = 1.8             # trailing stop arms once peak >= 1.8x entry
TRAIL_GIVEBACK = 0.70       # ... and fires at 70% of the peak price
RUG_CRASH = 0.55            # price vs ~4 trades ago: get out now
STALL_TRADES = 100          # mint trades held without progress
STALL_QUIET_SLOTS = 3000    # slots (~20 min) with no trade on a held mint
SELL_RETRY_GAP = 10         # batches between sell orders on one mint


# --------------------------------------------------------------------------
# Per-coin market state, folded from the batch events
# --------------------------------------------------------------------------

def curve_price(virtual_quote, virtual_token):
    """Lamports per token base unit from virtual reserves, or None."""
    if virtual_quote > 0 and virtual_token > 0:
        return virtual_quote / virtual_token
    return None


class Coin:
    __slots__ = ("mint", "birth_price", "peak_price", "last_price", "prices",
                 "trades", "buys", "sells", "buy_sol", "sell_sol", "traders",
                 "last_side", "last_slot", "biggest_sell")

    def __init__(self, mint):
        self.mint = mint
        self.birth_price = None
        self.peak_price = None
        self.last_price = None
        self.prices = deque(maxlen=24)   # recent trade prices, oldest first
        self.trades = 0
        self.buys = 0
        self.sells = 0
        self.buy_sol = 0.0
        self.sell_sol = 0.0
        self.traders = set()
        self.last_side = None
        self.last_slot = None
        self.biggest_sell = 0.0

    def note_price(self, price):
        if price is None or price <= 0:
            return
        if self.birth_price is None:
            self.birth_price = price
        self.last_price = price
        self.peak_price = price if self.peak_price is None \
            else max(self.peak_price, price)

    def observe_trade(self, event):
        sol = int(event["quote_amount"]) / LAMPORTS
        if event["is_buy"]:
            self.buys += 1
            self.buy_sol += sol
            self.last_side = "buy"
        else:
            self.sells += 1
            self.sell_sol += sol
            self.last_side = "sell"
            self.biggest_sell = max(self.biggest_sell, sol)
        self.trades += 1
        if len(self.traders) < 64:
            self.traders.add(event["user"])
        price = curve_price(int(event["virtual_quote_reserves"]),
                            int(event["virtual_token_reserves"]))
        self.note_price(price)
        if price is not None and price > 0:
            self.prices.append(price)
        self.last_slot = event["slot"]

    def price_ago(self, steps):
        if len(self.prices) > steps:
            return self.prices[-1 - steps]
        return None

    @property
    def buy_share(self):
        total = self.buy_sol + self.sell_sol
        return self.buy_sol / total if total > 0 else 0.0


# --------------------------------------------------------------------------
# The bot: one decision per batch, positions read from the harness account
# --------------------------------------------------------------------------

class SenjaMomentum:
    def __init__(self):
        self.coins = {}          # mint -> Coin, first-seen order
        self.exited = set()      # never re-buy a coin we already left
        self.entry_trades = {}   # mint -> coin trade count when we bought
        self.position_peak = {}  # mint -> best price seen while holding
        self.took_profit = {}    # mint -> [tp1_done, tp2_done]
        self.last_sell_seq = {}  # mint -> seq of our last sell order
        self.last_buy_slot = None

    # -- fold one batch's events and fills into local state ----------------
    def ingest(self, batch):
        touched = []
        for event in batch["events"]:
            mint = event["mint"]
            coin = self.coins.get(mint)
            if coin is None:
                coin = self.coins[mint] = Coin(mint)
            kind = event["event"]
            if kind == "CreateEvent":
                coin.note_price(curve_price(
                    int(event["virtual_quote_reserves"]),
                    int(event["virtual_token_reserves"])))
                coin.last_slot = event["slot"]
            elif kind == "TradeEvent":
                coin.observe_trade(event)
                if mint not in touched:
                    touched.append(mint)
            # CompleteEvent: the harness closes the position itself.
        for fill in batch["fills"]:
            # A refused buy means the setup was not really available at
            # our price; do not keep paying failed-tx fees retrying it.
            if fill["side"] == "buy" and fill["status"] != "filled":
                self.exited.add(fill["mint"])
        return touched

    # -- entry scoring ------------------------------------------------------
    def entry_stake_sol(self, coin):
        """Desired stake in SOL if the coin passes every gate, else 0."""
        if coin.mint in self.exited:
            return 0.0
        price = coin.last_price
        if not price or not coin.birth_price:
            return 0.0
        if coin.trades < MIN_TRADES or coin.buys < MIN_BUYS:
            return 0.0
        if len(coin.traders) < MIN_TRADERS:
            return 0.0
        if coin.buy_sol < MIN_BUY_SOL or coin.buy_share < MIN_BUY_SHARE:
            return 0.0
        if coin.last_side != "buy":
            return 0.0
        rise = price / coin.birth_price
        if rise < MIN_RISE_FROM_BIRTH or rise > MAX_RISE_FROM_BIRTH:
            return 0.0
        if coin.peak_price and price < coin.peak_price * (1 - MAX_DRAWDOWN_FROM_PEAK):
            return 0.0                      # the move already rolled over
        ten_ago = coin.price_ago(10)
        if ten_ago and price < ten_ago * MIN_RECENT_MOMENTUM:
            return 0.0                      # momentum has gone flat
        five_ago = coin.price_ago(5)
        if five_ago and price > five_ago * MAX_RECENT_SPIKE:
            return 0.0                      # vertical: wait, don't chase
        # A single whale sell larger than our whole stake is a warning.
        if coin.biggest_sell > max(3.0, coin.buy_sol * 0.45):
            return 0.0
        strong = coin.buy_share >= 0.78 and rise >= 2.6 and coin.buys >= 16
        return STRONG_STAKE_SOL if strong else BASE_STAKE_SOL

    # -- exits --------------------------------------------------------------
    def exit_orders(self, state, batch, order_budget):
        orders = []
        pending_sell = {}
        for pending in state.pending.values():
            if pending.order["side"] == "sell":
                mint = pending.order["mint"]
                pending_sell[mint] = pending_sell.get(mint, 0) \
                    + int(pending.order["token_amount"])
        for mint, holding in state.positions.items():
            if len(orders) >= order_budget:
                break
            curve = state.curves.get(mint)
            if curve is not None and curve.complete:
                continue                    # harness closes it for us
            available = holding.token_amount - pending_sell.get(mint, 0)
            if available <= 0:
                continue                    # a sell is already in flight
            if batch["seq"] - self.last_sell_seq.get(mint, -10**9) < SELL_RETRY_GAP:
                continue
            coin = self.coins.get(mint)
            price = None
            if curve is not None:
                price = curve_price(curve.virtual_quote_reserves,
                                    curve.virtual_token_reserves)
            if price is None and coin is not None:
                price = coin.last_price
            entry_price = holding.cost_lamports / holding.token_amount
            if price:
                peak = self.position_peak.get(mint, entry_price)
                self.position_peak[mint] = max(peak, price)
            ratio = price / entry_price if price else None
            flags = self.took_profit.setdefault(mint, [False, False])

            fraction = 0.0
            if ratio is not None:
                four_ago = coin.price_ago(4) if coin else None
                peak = self.position_peak.get(mint, entry_price)
                if four_ago and price < four_ago * RUG_CRASH:
                    fraction = 1.0                      # rug in progress
                elif ratio <= STOP_LOSS:
                    fraction = 1.0                      # stop-loss
                elif peak >= entry_price * TRAIL_ARM \
                        and price <= peak * TRAIL_GIVEBACK:
                    fraction = 1.0                      # trailing stop
                elif ratio >= TAKE_PROFIT_2 and not flags[1]:
                    fraction = 0.5
                    flags[1] = flags[0] = True
                elif ratio >= TAKE_PROFIT_1 and not flags[0]:
                    fraction = 0.5
                    flags[0] = True
                elif coin is not None \
                        and coin.trades - self.entry_trades.get(mint, 0) >= STALL_TRADES \
                        and ratio < 1.25 and peak < entry_price * 1.6:
                    fraction = 1.0                      # went nowhere
            if fraction == 0.0 and coin is not None \
                    and coin.last_slot is not None \
                    and batch["slot"] - coin.last_slot >= STALL_QUIET_SLOTS:
                fraction = 1.0                          # dead coin, free the slot

            if fraction > 0:
                amount = available if fraction >= 1.0 \
                    else max(1, int(available * fraction))
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": amount,
                               "max_slippage_bps": SELL_SLIPPAGE_BPS})
                self.last_sell_seq[mint] = batch["seq"]
                if fraction >= 1.0:
                    self.exited.add(mint)
        return orders

    # -- one batch ------------------------------------------------------------
    def on_batch(self, state, batch):
        touched = self.ingest(batch)
        caps = state.hello["caps"]
        order_budget = caps["max_orders_per_batch"]

        # Exits first: freeing cash and slots before new entries, and a
        # crashing held coin leaves before we buy anything else.
        orders = self.exit_orders(state, batch, order_budget)

        # Forget bookkeeping for positions that are fully closed.
        for mint in list(self.position_peak):
            if mint not in state.positions:
                del self.position_peak[mint]
                self.took_profit.pop(mint, None)
                self.entry_trades.pop(mint, None)

        pending_buy_mints = {p.order["mint"] for p in state.pending.values()
                             if p.order["side"] == "buy"}
        deployed = sum(h.cost_lamports for h in state.positions.values())
        deployed += sum(int(p.order["quote_lamports"])
                        for p in state.pending.values()
                        if p.order["side"] == "buy")
        free = state.free_cash_lamports()
        tx_fee = state.tx_fee_lamports()
        slots = caps["max_open_positions"] - state.committed_position_count()

        candidates = []
        for mint in touched:
            if mint in state.positions or mint in pending_buy_mints:
                continue
            stake_sol = self.entry_stake_sol(self.coins[mint])
            if stake_sol > 0:
                candidates.append((stake_sol, mint))
        # Strongest setups first; mint name breaks ties deterministically.
        candidates.sort(key=lambda item: (-item[0], item[1]))

        if self.last_buy_slot is not None \
                and batch["slot"] - self.last_buy_slot < BUY_COOLDOWN_SLOTS:
            return orders
        buys = 0
        for stake_sol, mint in candidates:
            if buys >= MAX_BUYS_PER_BATCH or slots <= 0:
                break
            if len(orders) >= order_budget:
                break
            # The harness caps one batch's buys on a coin at a slice of
            # its real quote reserves; never ask for more than that.
            cap = state.max_buy_lamports(mint)
            stake = min(int(stake_sol * LAMPORTS), cap,
                        free - int(CASH_BUFFER_SOL * LAMPORTS),
                        int(MAX_DEPLOYED_SOL * LAMPORTS) - deployed)
            if stake < int(MIN_STAKE_SOL * LAMPORTS) or free < stake + tx_fee:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": stake,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            self.entry_trades[mint] = self.coins[mint].trades
            self.last_buy_slot = batch["slot"]
            free -= stake + tx_fee
            deployed += stake
            slots -= 1
            buys += 1
        return orders


if __name__ == "__main__":
    makefun_bot.run(SenjaMomentum().on_batch)
