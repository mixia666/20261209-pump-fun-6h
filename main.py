"""Pump.fun 6H paper-trading bot for make.fun's pumpfun-replay/v2 harness.

Strategy: early-momentum sniper with staged exits.

  * Entry: a coin becomes a candidate at its CreateEvent. It is bought once,
    and only once, when it shows real early demand while still young and
    still cheap: at least 5 trades, real SOL reserves of 1 SOL or more (so
    the 1%-of-real-reserve size cap allows a >= 0.01 SOL buy), price up
    >= 8% from its creation price but no more than 30% above it, created
    no more than 6_000 slots ago, cumulative buy volume >= 1.5 SOL and at
    least twice the sell volume, and still rising (price above its
    3rd-trade price). Stake is min(0.20 SOL, the size cap). At most 5 open
    positions.
  * Exit: sell the whole position when any of these fires:
      - take profit at +35% over the entry price,
      - trailing stop: once up >= 20%, sell if the price falls 8% off its peak,
      - stop loss at -12% under the entry price,
      - time stop: held more than 12_000 slots without an exit firing.
    A completed curve is never sold by hand; the harness closes it.
  * Safety: only the rules above place orders; no shorts, no leverage, no
    reading the clock, the environment or unseeded randomness, so two runs
    produce byte-identical action logs. All prices are compared with integer
    cross-multiplication on the virtual reserves (price = virtual SOL
    reserves / virtual token reserves), never floats.

Paper money only. No real funds are traded.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

LAMPORTS_PER_SOL = makefun_bot.LAMPORTS_PER_SOL

# --- hardcoded strategy parameters (risk controls live in code) ---
MIN_TRADES = 5                    # trades seen before a coin may be bought
MIN_REAL_SOL = LAMPORTS_PER_SOL   # 1 SOL of real reserves -> size cap >= 0.01 SOL
MIN_BUY_VOLUME = 3 * LAMPORTS_PER_SOL // 2   # 1.5 SOL of cumulative buys
BUY_DOMINANCE_NUM = 2             # buys must be >= 2x sells (real demand)
ENTRY_GAIN_BPS = 800              # price >= creation price * 1.08
ENTRY_CEILING_BPS = 3000          # ... but no more than creation price * 1.30
MAX_ENTRY_AGE_SLOTS = 6000        # buy only young coins (early rise, not the top)
RISE_BPS = 300                    # price >= 3rd-trade price * 1.03 (still rising)
MAX_STAKE = LAMPORTS_PER_SOL // 5  # 0.20 SOL per coin at most
BUY_SLIPPAGE_BPS = 1000           # 10% on buys (2-slot latency moves fast)
SELL_SLIPPAGE_BPS = 500           # 5% on sells
TAKE_PROFIT_BPS = 3500            # +35% over the entry price
TRAIL_ARM_BPS = 2000              # trailing stop arms at +20%
TRAIL_DROP_BPS = 800              # sell 8% below the peak once armed
STOP_LOSS_BPS = 1200              # -12% under the entry price
MAX_HOLD_SLOTS = 12000            # time stop


def _above(price_num, price_den, ref_num, ref_den, bps):
    """True when price >= ref * (1 + bps / 10000), integer math only."""
    return price_num * ref_den * 10000 >= ref_num * price_den * (10000 + bps)


def _below(price_num, price_den, ref_num, ref_den, bps):
    """True when price <= ref * (1 - bps / 10000), integer math only."""
    return price_num * ref_den * 10000 <= ref_num * price_den * (10000 - bps)


class Coin:
    """Per-mint tracking, in first-seen order (dicts keep insertion order)."""

    __slots__ = (
        "mint", "p0_num", "p0_den", "p3_num", "p3_den", "trades",
        "buy_volume", "sell_volume", "decided", "entry_num", "entry_den",
        "entry_slot", "peak_num", "peak_den", "created_slot",
    )

    def __init__(self, mint, p_num, p_den, created_slot=0):
        self.mint = mint
        self.p0_num = p_num
        self.p0_den = p_den
        self.p3_num = p_num
        self.p3_den = p_den
        self.trades = 0
        self.buy_volume = 0
        self.sell_volume = 0
        self.decided = False
        self.entry_num = 0
        self.entry_den = 1
        self.entry_slot = 0
        self.peak_num = 0
        self.peak_den = 1
        self.created_slot = created_slot


COINS = {}          # mint -> Coin, first-seen order
PENDING_SELLS = {}  # mint -> True while a sell for it is unfilled


def on_batch(state, batch):
    orders = []
    caps = state.hello["caps"]
    tx_fee = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    slots_open = caps["max_open_positions"] - state.committed_position_count()

    # Fold this batch's fills into per-coin tracking first: a filled buy
    # reprices the entry at what was actually paid (quote / tokens).
    for fill in batch["fills"]:
        if fill["side"] == "buy" and fill["status"] == "filled":
            coin = COINS.get(fill["mint"])
            tokens = int(fill["token_amount"])
            quote = int(fill["quote_lamports"])
            if coin is not None and tokens > 0:
                coin.entry_num = quote
                coin.entry_den = tokens
                coin.entry_slot = state.slot
                coin.peak_num = quote
                coin.peak_den = tokens

    # Fold this batch's events into per-coin tracking.
    for event in batch["events"]:
        kind = event["event"]
        mint = event["mint"]
        if kind == "CreateEvent":
            if mint not in COINS:
                COINS[mint] = Coin(
                    mint,
                    int(event["virtual_quote_reserves"]),
                    int(event["virtual_token_reserves"]),
                    int(event["slot"]),
                )
        elif kind == "TradeEvent":
            coin = COINS.get(mint)
            if coin is None:
                curve = state.curves.get(mint)
                if curve is None:
                    continue
                coin = Coin(mint, curve.virtual_quote_reserves,
                            curve.virtual_token_reserves)
                COINS[mint] = coin
            coin.trades += 1
            if event["is_buy"]:
                coin.buy_volume += int(event["sol_amount"])
            else:
                coin.sell_volume += int(event["sol_amount"])
            if coin.trades == 3:
                curve = state.curves.get(mint)
                if curve is not None:
                    coin.p3_num = curve.virtual_quote_reserves
                    coin.p3_den = curve.virtual_token_reserves
        elif kind == "CompleteEvent":
            coin = COINS.get(mint)
            if coin is not None:
                coin.decided = True

    # Exits first: sell positions whose rule fired. One sell per mint.
    for mint, holding in state.positions.items():
        if mint in PENDING_SELLS:
            continue
        coin = COINS.get(mint)
        curve = state.curves.get(mint)
        if coin is None or curve is None or curve.complete:
            continue
        price_num = curve.virtual_quote_reserves
        price_den = curve.virtual_token_reserves
        if price_den == 0:
            continue
        # Track the peak since entry for the trailing stop.
        if coin.peak_num == 0 or price_num * coin.peak_den > coin.peak_num * price_den:
            coin.peak_num = price_num
            coin.peak_den = price_den
        fire = False
        if _above(price_num, price_den, coin.entry_num, coin.entry_den,
                  TAKE_PROFIT_BPS):
            fire = True
        elif _above(coin.peak_num, coin.peak_den, coin.entry_num,
                    coin.entry_den, TRAIL_ARM_BPS) and _below(
                        price_num, price_den, coin.peak_num, coin.peak_den,
                        TRAIL_DROP_BPS):
            fire = True
        elif _below(price_num, price_den, coin.entry_num, coin.entry_den,
                    STOP_LOSS_BPS):
            fire = True
        elif state.slot - coin.entry_slot > MAX_HOLD_SLOTS:
            fire = True
        if fire and len(orders) < caps["max_orders_per_batch"]:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            PENDING_SELLS[mint] = True

    # Entries: coins with trades in this batch, in event order.
    seen_this_batch = []
    for event in batch["events"]:
        mint = event["mint"]
        if mint not in seen_this_batch:
            seen_this_batch.append(mint)
    for mint in seen_this_batch:
        if slots_open <= 0 or len(orders) >= caps["max_orders_per_batch"]:
            break
        coin = COINS.get(mint)
        if coin is None or coin.decided:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            coin.decided = True
            continue
        if coin.trades < MIN_TRADES:
            continue
        if curve.real_quote_reserves < MIN_REAL_SOL:
            continue
        if coin.buy_volume < MIN_BUY_VOLUME:
            continue
        if coin.buy_volume < BUY_DOMINANCE_NUM * coin.sell_volume:
            continue
        price_num = curve.virtual_quote_reserves
        price_den = curve.virtual_token_reserves
        if price_den == 0:
            continue
        if not _above(price_num, price_den, coin.p0_num, coin.p0_den,
                      ENTRY_GAIN_BPS):
            continue
        if _above(price_num, price_den, coin.p0_num, coin.p0_den,
                  ENTRY_CEILING_BPS):
            continue
        if state.slot - coin.created_slot > MAX_ENTRY_AGE_SLOTS:
            coin.decided = True
            continue
        if not _above(price_num, price_den, coin.p3_num, coin.p3_den,
                      RISE_BPS):
            continue
        cap = state.max_buy_lamports(mint)
        stake = cap if cap < MAX_STAKE else MAX_STAKE
        if stake < 10000000:  # round trips must be >= 0.01 SOL
            continue
        if free < stake + tx_fee:
            continue
        coin.decided = True
        coin.entry_num = price_num
        coin.entry_den = price_den
        coin.entry_slot = state.slot
        coin.peak_num = price_num
        coin.peak_den = price_den
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": stake,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        free -= stake + tx_fee
        slots_open -= 1

    # A pending sell that got its fill is no longer pending.
    for fill in batch["fills"]:
        if fill["side"] == "sell":
            PENDING_SELLS.pop(fill["mint"], None)

    return orders


def on_done(state, done):
    sys.stderr.write(
        "done: batches=%d cash=%d positions=%d coins_seen=%d\n"
        % (state.seq, state.cash, len(state.positions), len(COINS))
    )


makefun_bot.run(on_batch, on_done=on_done)
