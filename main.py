"""Crowd-velocity dip-ladder bot for the pump.fun replay harness.

Hello, batch, orders, slot: the shim hands us one batch per slot and we
answer with orders. The idea, in one breath: most launches die in their
second hour and only about one in sixty graduates, so we never snipe a
fresh mint and never marry one either. We wait until a young coin has
already pulled a real crowd of distinct buyers and its real quote
reserve has multiplied inside a few hundred slots, then we take a seat
sized off that reserve, add only on dips inside a position that is
still healthy, harvest hard into strength, and leave on a trailing
stop, a hard stop, a time stop, or silence. A drawdown brake stops new
entries long before the guardrail and flattens everything if equity
keeps falling. Everything is deterministic: no clock, no randomness,
sorted candidates, pure standard library.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# Entry gate: a young coin with a proven crowd and reserve velocity.
AGE_MIN = 40            # slots since create before we even look
AGE_MAX = 450           # older than this the crowd moment has passed
RQ_MIN = 3.5            # real quote reserve, SOL
RQ_MAX = 39.0
BUYERS_MIN = 25         # distinct buyer wallets seen
RATIO_MIN = 1.05        # buy volume / sell volume so far
VEL_SLOTS = 250         # reserve velocity lookback
VEL_MIN = 2.1          # rq now / rq VEL_SLOTS ago
BUYVOL_MIN = 1.2        # SOL of buys seen

# Sizing and adds.
STAKE_BPS = 88          # of real reserve, under the 100bps aggregate cap
STAKE_MAX_FRAC = 0.032  # of equity, per order
CONC_MAX_FRAC = 0.34    # of equity, per coin all-in
ADDS_MAX = 13
ADD_GAP = 5             # slots between adds
ADD_DIP = 0.995        # add when price <= this * running peak
ADD_GAIN_MIN = 1.03     # and position gain still at least this

# Exits.
HARVEST1 = 2.5          # sell HARVEST_FRAC of tokens at this gain
HARVEST2 = 3.5         # and again at this gain
HARVEST_FRAC = 0.15
TRAIL_ARM = 1.30        # trailing stop arms above this peak gain
TRAIL = 0.8            # exit when price < TRAIL * peak price
STOP = 0.92            # hard stop on gain
HOLD_MAX = 320          # slots
SILENCE_MAX = 130       # slots without a trade on the mint
COOLDOWN = 200          # slots before re-entering an exited mint

# Drawdown brake, well under the 50% guardrail.
BRAKE_NO_ENTRY = 0.74   # equity / peak equity: stop opening
BRAKE_FLATTEN = 0.66    # equity / peak equity: sell everything

SHELF_RQ_MAX = 0.0      # graduation-shelf second class, 0 = off
SHELF_BUYERS = 40
SHELF_VEL = 1.4
ACCEL_MIN = 0.0         # reserve growth over 60 slots, 0 = off
CREATOR_VETO = 0        # 1 = block entry / exit when creator sells
ADD_GAIN_SCALE = 0.0    # add stake multiplier per unit gain above 1
SCORE_MODE = 0          # 0 vel*buyers, 1 vel*rq, 2 buyers, 3 vel^2*buyers
HARVEST3 = 0.0          # third harvest gain, 0 = off
FRESH_MAX = 0           # entry only if last trade within N slots, 0 = off
TRADES_MIN = 65         # entry only after N trades seen on the mint
VEL_STAKE_SCALE = 0.0   # entry stake multiplier per unit velocity above VEL_MIN
SELL_PRESSURE = 0.0     # exit if sell_vol > N * buy_vol while held, 0 = off
BUYER_RATE_MIN = 16.0   # distinct buyers per 100 slots of age, 0 = off
WHALE_MAX = 0.0         # max single-buy share of buy volume, 0 = off
RQ_PER_BUYER_MAX = 0.0  # SOL reserve per distinct buyer cap, 0 = off
SELL_CHUNK_BPS = 92     # sell chunks sized off real reserve
PENDING_TIMEOUT = 14    # slots before we treat an order as dead
SLIPPAGE_BPS = 2500


class Coin:
    __slots__ = (
        "created", "buyers", "buy_vol", "sell_vol", "hist", "last_trade", "trades", "max_buy",
        "entry_slot", "peak_price", "adds", "last_add", "harvested",
        "exit_slot", "pending_buy_slot", "pending_sell_slot",
        "creator", "creator_sold",
    )

    def __init__(self, created):
        self.created = created
        self.buyers = set()
        self.buy_vol = 0
        self.sell_vol = 0
        self.hist = []            # (slot, real_quote_lamports), sparse
        self.last_trade = created
        self.trades = 0
        self.max_buy = 0
        self.entry_slot = None
        self.peak_price = 0.0
        self.adds = 0
        self.last_add = -10**9
        self.harvested = 0
        self.exit_slot = -10**9
        self.pending_buy_slot = None
        self.pending_sell_slot = None
        self.creator = None
        self.creator_sold = False


coins = {}
peak_equity = 0.0
flattened = False


def price_of(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def equity_of(state):
    total = float(state.cash)
    for mint, hold in state.positions.items():
        curve = state.curves.get(mint)
        if curve is not None:
            total += hold.token_amount * price_of(curve) * 0.97
    return total


def rq_then(coin, slot):
    """Real reserve at or before slot, from the sparse history."""
    best = None
    for s, rq in coin.hist:
        if s > slot:
            break
        best = rq
    return best


def observe(state, batch):
    slot = batch["slot"]
    for e in batch["events"]:
        mint = e["mint"]
        coin = coins.get(mint)
        if coin is None:
            created = e["slot"] if e["event"] == "CreateEvent" else None
            coin = Coin(created)
            coins[mint] = coin
        if e["event"] == "CreateEvent" and coin.created is None:
            coin.created = e["slot"]
            coin.creator = e.get("creator") or e.get("user")
        if e["event"] == "TradeEvent":
            coin.last_trade = e["slot"]
            coin.trades += 1
            amount = int(e.get("quote_amount") or e.get("sol_amount") or 0)
            if e.get("is_buy"):
                coin.buy_vol += amount
                if amount > coin.max_buy:
                    coin.max_buy = amount
                user = e.get("user")
                if user:
                    coin.buyers.add(user)
            else:
                coin.sell_vol += amount
                if coin.creator and e.get("user") == coin.creator:
                    coin.creator_sold = True
            rq = int(e.get("real_quote_reserves") or 0)
            if not coin.hist or slot - coin.hist[-1][0] >= 8:
                coin.hist.append((slot, rq))
                if len(coin.hist) > 160:
                    coin.hist = coin.hist[-120:]


def sell_orders(state, mint, tokens, budget):
    """Chunk a sell so each order's quote value stays under the cap."""
    curve = state.curves.get(mint)
    if curve is None or tokens <= 0 or budget <= 0:
        return []
    price = price_of(curve)
    if price <= 0:
        return []
    chunk_quote = max(int(curve.real_quote_reserves * SELL_CHUNK_BPS / 10000), SOL // 200)
    chunk_tokens = max(int(chunk_quote / price), 1)
    orders = []
    left = tokens
    while left > 0 and len(orders) < budget:
        take = min(left, chunk_tokens)
        orders.append({"side": "sell", "mint": mint, "token_amount": take,
                       "max_slippage_bps": SLIPPAGE_BPS})
        left -= take
    return orders


def on_batch(state, batch):
    global peak_equity, flattened
    slot = batch["slot"]
    observe(state, batch)
    caps = state.hello["caps"]
    max_orders = caps["max_orders_per_batch"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    equity = equity_of(state)
    if equity > peak_equity:
        peak_equity = equity
    dd_ratio = equity / peak_equity if peak_equity > 0 else 1.0
    if dd_ratio < BRAKE_FLATTEN:
        flattened = True
    orders = []

    # Pending orders that never reported back stop blocking us.
    for coin in coins.values() if slot % 16 == 0 else ():
        if coin.pending_buy_slot is not None and slot - coin.pending_buy_slot > PENDING_TIMEOUT:
            coin.pending_buy_slot = None
        if coin.pending_sell_slot is not None and slot - coin.pending_sell_slot > PENDING_TIMEOUT:
            coin.pending_sell_slot = None
    # A fill we can see in positions clears the pending flags.
    for mint in state.positions:
        coin = coins.get(mint)
        if coin is not None:
            coin.pending_buy_slot = None
            if coin.entry_slot is None:
                coin.entry_slot = slot
                coin.peak_price = price_of(state.curves[mint]) if mint in state.curves else 0.0

    # --- exits first: they free seats and cash for entries ---
    for mint in sorted(state.positions):
        if len(orders) >= max_orders:
            break
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        hold = state.positions[mint]
        if coin is None or curve is None or curve.complete:
            continue
        if coin.pending_sell_slot is not None:
            continue
        price = price_of(curve)
        if price > coin.peak_price:
            coin.peak_price = price
        cost = hold.cost_lamports
        gain = (hold.token_amount * price / cost) if cost > 0 else 1.0
        held = slot - (coin.entry_slot if coin.entry_slot is not None else slot)
        silent = slot - coin.last_trade
        sell_frac = 0.0
        if flattened or gain < STOP or held > HOLD_MAX or silent > SILENCE_MAX \
                or (CREATOR_VETO and coin.creator_sold) \
                or (SELL_PRESSURE > 0 and coin.sell_vol > SELL_PRESSURE * max(coin.buy_vol, 1)):
            sell_frac = 1.0
        elif coin.peak_price > 0 and gain > TRAIL_ARM and price < TRAIL * coin.peak_price:
            sell_frac = 1.0
        elif coin.harvested == 0 and gain >= HARVEST1:
            sell_frac = HARVEST_FRAC
            coin.harvested = 1
        elif coin.harvested == 1 and gain >= HARVEST2:
            sell_frac = HARVEST_FRAC
        elif HARVEST3 > 0 and coin.harvested == 2 and gain >= HARVEST3:
            sell_frac = HARVEST_FRAC
            coin.harvested = 2
        if sell_frac > 0:
            tokens = int(hold.token_amount * sell_frac)
            chunk = sell_orders(state, mint, tokens, max_orders - len(orders))
            if chunk:
                orders.extend(chunk)
                coin.pending_sell_slot = slot
                if sell_frac >= 1.0:
                    coin.exit_slot = slot
                    coin.entry_slot = None
                    coin.adds = 0
                    coin.harvested = 0
                    coin.peak_price = 0.0

    if flattened or dd_ratio < BRAKE_NO_ENTRY:
        return orders

    seats = caps["max_open_positions"] - state.committed_position_count()

    # --- dip adds inside healthy held positions ---
    for mint in sorted(state.positions):
        if len(orders) >= max_orders:
            break
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        hold = state.positions[mint]
        if coin is None or curve is None or curve.complete:
            continue
        if coin.pending_buy_slot is not None or coin.pending_sell_slot is not None:
            continue
        if coin.adds >= ADDS_MAX or slot - coin.last_add < ADD_GAP:
            continue
        if hold.cost_lamports > CONC_MAX_FRAC * equity:
            continue
        price = price_of(curve)
        gain = (hold.token_amount * price / hold.cost_lamports) if hold.cost_lamports > 0 else 1.0
        if coin.peak_price <= 0 or price > ADD_DIP * coin.peak_price or gain < ADD_GAIN_MIN:
            continue
        amount = int(curve.real_quote_reserves * STAKE_BPS / 10000)
        cap_frac = STAKE_MAX_FRAC * (1.0 + ADD_GAIN_SCALE * max(gain - 1.0, 0.0))
        amount = min(amount, int(cap_frac * equity), state.max_buy_lamports(mint))
        if amount < SOL // 100 or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": SLIPPAGE_BPS})
        free -= amount + tx
        coin.pending_buy_slot = slot
        coin.last_add = slot
        coin.adds += 1

    # --- fresh entries, best crowd first ---
    if seats > 0 and len(orders) < max_orders and slot % 4 == 0:
        cands = []
        for mint, coin in coins.items():
            if mint in state.positions or coin.created is None:
                continue
            if CREATOR_VETO and coin.creator_sold:
                continue
            if FRESH_MAX and slot - coin.last_trade > FRESH_MAX:
                continue
            if coin.trades < TRADES_MIN:
                continue
            if coin.pending_buy_slot is not None:
                continue
            age = slot - coin.created
            if age < AGE_MIN or age > AGE_MAX:
                if not (SHELF_RQ_MAX > 0 and AGE_MAX < age <= 900):
                    continue
            if slot - coin.exit_slot < COOLDOWN:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            rq = curve.real_quote_reserves / SOL
            shelf = SHELF_RQ_MAX > RQ_MAX and RQ_MAX < rq <= SHELF_RQ_MAX
            if rq < RQ_MIN or (rq > RQ_MAX and not shelf):
                continue
            if len(coin.buyers) < (SHELF_BUYERS if shelf else BUYERS_MIN):
                continue
            if coin.buy_vol < BUYVOL_MIN * SOL:
                continue
            if coin.buy_vol < RATIO_MIN * max(coin.sell_vol, 1):
                continue
            old = rq_then(coin, slot - VEL_SLOTS)
            if old is None or old <= 0:
                continue
            vel = curve.real_quote_reserves / old
            if vel < (SHELF_VEL if shelf else VEL_MIN):
                continue
            if ACCEL_MIN > 0:
                recent = rq_then(coin, slot - 60)
                if recent is None or recent <= 0:
                    continue
                if curve.real_quote_reserves / recent < ACCEL_MIN:
                    continue
            if SCORE_MODE == 1:
                score = vel * rq
            elif SCORE_MODE == 2:
                score = float(len(coin.buyers))
            elif SCORE_MODE == 3:
                score = vel * vel * len(coin.buyers)
            else:
                score = vel * len(coin.buyers)
            if BUYER_RATE_MIN > 0 and len(coin.buyers) * 100.0 / max(age, 1) < BUYER_RATE_MIN:
                continue
            if WHALE_MAX > 0 and coin.max_buy > WHALE_MAX * max(coin.buy_vol, 1):
                continue
            if RQ_PER_BUYER_MAX > 0 and rq / max(len(coin.buyers), 1) > RQ_PER_BUYER_MAX:
                continue
            cands.append((-score, mint, vel))
        cands.sort()
        for _neg, mint, vel in cands:
            if seats <= 0 or len(orders) >= max_orders:
                break
            coin = coins[mint]
            curve = state.curves[mint]
            amount = int(curve.real_quote_reserves * STAKE_BPS / 10000)
            cap = STAKE_MAX_FRAC * (1.0 + VEL_STAKE_SCALE * max(vel - VEL_MIN, 0.0))
            amount = min(amount, int(cap * equity), state.max_buy_lamports(mint))
            if amount < SOL // 100 or free < amount + tx:
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": SLIPPAGE_BPS})
            free -= amount + tx
            seats -= 1
            coin.pending_buy_slot = slot
            coin.entry_slot = slot
            coin.peak_price = price_of(curve)
            coin.adds = 0
            coin.harvested = 0
            coin.last_add = slot
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
