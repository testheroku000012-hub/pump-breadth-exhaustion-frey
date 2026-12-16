"""Pump.fun 6H Paper Sprint (Dec 14) bot: unique-buyer breadth + sell-pressure exhaustion.

Idea: a bonding-curve coin that has dipped 8-45% from its peak but is being
re-accumulated by many distinct buyers (>=10 unique buyers in the last 80
slots, >=60% buy share of quote flow) while sell flow in the second half of
that window has faded to <=100% of the first half, and whose price has
reclaimed its level from 60 slots ago, is more likely to continue than a
coin pumped by one wallet. Only young coins (age <= 4000 slots) with at
least 15 trades qualify. Entries are small (0.5% of real quote reserves,
capped 0.15 SOL); positions are pyramided on +30% steps (only once up
>= 0.95x, 1% of reserves per add, capped 1.0 SOL total cost) and
harvested in tranches (45% at 1.6x repeatable, 50% at 2.8x); losers are
cut by stop / trailing (22% give-back after a 1.35x peak) / reserve-drop /
stall / time (900 slots below 1.6x) exits. A 35% equity drawdown pauses
all new risk, and a 600-slot cooldown follows a full close.

Deterministic: no clock, environment, or randomness is read. Dicts are
iterated in insertion order and entry candidates are sorted with a mint
tie-break, so two runs over the same replay produce identical orders.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
MAX_SLIPPAGE_BPS = 10_000
MIN_BUY = SOL // 100  # 0.01 SOL
ORDER_COOLDOWN = 4  # slots between orders on the same mint
REENTRY_COOLDOWN = 600  # slots after a position fully closes
MAX_COMMITTED = 5
MAX_ENTRIES_PER_MINT = 2
FLOW_WINDOW = 80  # slots
HIST_KEEP = 3000  # slots

# Per-mint market state, insertion ordered by first sighting.
# mint -> dict(born, peak_p, peak_rq, peak_rq_slot, flow, hist, trades,
#              last_order, entries, cooldown_until)
# flow: deque of (slot, signed quote lamports, buyer user or None for sells)
# hist: deque of (slot, price, real_quote_reserves), sampled every >=5 slots
mints = {}

# Per-position tracking, insertion ordered.
# mint -> dict(first_slot, adds, peak_p, last_add_p, harvested)
pos_track = {}

prev_position_mints = set()
equity_peak = 0.0


def _price(virtual_quote, virtual_token):
    if virtual_token <= 0:
        return 0.0
    return virtual_quote / virtual_token


def _new_mint(born_slot):
    return {
        "born": born_slot,
        "peak_p": 0.0,
        "peak_rq": 0,
        "peak_rq_slot": born_slot,
        "flow": deque(),
        "hist": deque(),
        "trades": 0,
        "last_order": -10**9,
        "entries": 0,
        "cooldown_until": -10**9,
    }


def _observe(mint, slot, price, real_quote):
    """Update peak price / peak reserves / sampled history for one mint."""
    info = mints[mint]
    if price > info["peak_p"]:
        info["peak_p"] = price
    if real_quote > info["peak_rq"]:
        info["peak_rq"] = real_quote
        info["peak_rq_slot"] = slot
    hist = info["hist"]
    if not hist or slot - hist[-1][0] >= 5:
        hist.append((slot, price, real_quote))
    while hist and hist[0][0] < slot - HIST_KEEP:
        hist.popleft()
    flow = info["flow"]
    while flow and flow[0][0] < slot - 400:
        flow.popleft()


def _trade_fields(event):
    """(is_buy, quote_lamports, user) from a TradeEvent, tolerating key spellings."""
    is_buy = event.get("is_buy")
    if not isinstance(is_buy, bool):
        is_buy = event.get("isBuy")
    if not isinstance(is_buy, bool):
        side = event.get("side")
        is_buy = side == "buy" if isinstance(side, str) else True
    quote = None
    for key in ("quote_amount", "quoteAmount", "sol_amount", "solAmount", "amount"):
        if event.get(key) is not None:
            quote = abs(int(event[key]))
            break
    user = None
    for key in ("user", "trader", "buyer"):
        if event.get(key) is not None:
            user = event[key]
            break
    return is_buy, quote or 0, user


def _ingest_events(batch):
    """Fold this batch's events into per-mint state; return touched mints in order."""
    touched = []
    seen = set()
    for event in batch["events"]:
        mint = event["mint"]
        slot = event["slot"]
        kind = event["event"]
        if mint not in seen:
            seen.add(mint)
            touched.append(mint)
        if kind == "CreateEvent":
            if mint not in mints:
                mints[mint] = _new_mint(slot)
            price = _price(int(event["virtual_quote_reserves"]), int(event["virtual_token_reserves"]))
            _observe(mint, slot, price, 0)
        elif kind == "TradeEvent":
            if mint not in mints:
                # No CreateEvent seen: tracked for completeness but never entered
                # (born stays None and the entry filter requires it).
                info = _new_mint(slot)
                info["born"] = None
                mints[mint] = info
            info = mints[mint]
            info["trades"] += 1
            is_buy, quote, user = _trade_fields(event)
            flow = info["flow"]
            flow.append((slot, quote if is_buy else -quote, user if is_buy else None))
            # Keep the deque bounded to the flow window; the entry scan
            # still applies its own > slot - FLOW_WINDOW filter.
            while flow and flow[0][0] < slot - FLOW_WINDOW:
                flow.popleft()
            price = _price(int(event["virtual_quote_reserves"]), int(event["virtual_token_reserves"]))
            _observe(mint, slot, price, int(event["real_quote_reserves"]))
    return touched


def _curve_price_rq(state, mint):
    curve = state.curves.get(mint)
    if curve is None:
        return 0.0, 0, True
    price = _price(curve.virtual_quote_reserves, curve.virtual_token_reserves)
    return price, curve.real_quote_reserves, curve.complete


def on_batch(state, batch):
    global equity_peak, prev_position_mints
    slot = batch["slot"]
    caps = state.hello["caps"]
    max_orders = min(16, caps["max_orders_per_batch"])
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    orders = []

    touched = _ingest_events(batch)

    # Position lifecycle: a mint that was held and no longer is has fully
    # closed -> start its re-entry cooldown and drop its tracking.
    current_positions = set(state.positions)
    for mint in prev_position_mints:
        if mint not in current_positions:
            info = mints.get(mint)
            if info is not None:
                info["cooldown_until"] = max(info["cooldown_until"], slot + REENTRY_COOLDOWN)
            pos_track.pop(mint, None)
    prev_position_mints = current_positions

    pending_mints = set()
    committed = set(state.positions)
    for pending in state.pending.values():
        pending_mints.add(pending.order["mint"])
        if pending.order["side"] == "buy":
            committed.add(pending.order["mint"])

    # Equity approximation and drawdown pause.
    equity = float(state.cash)
    for mint, holding in state.positions.items():
        price, _rq, _complete = _curve_price_rq(state, mint)
        equity += holding.token_amount * price * 0.9875
    if equity > equity_peak:
        equity_peak = equity
    dd_pause = equity_peak > 0 and equity < equity_peak * (1 - 0.35)

    def place(order):
        nonlocal free
        if len(orders) >= max_orders:
            return False
        orders.append(order)
        free -= tx
        if order["side"] == "buy":
            free -= order["quote_lamports"]
        info = mints.get(order["mint"])
        if info is not None:
            info["last_order"] = slot
        pending_mints.add(order["mint"])
        return True

    # --- Exits, then pyramid adds, per held position (insertion order). ---
    for mint, holding in state.positions.items():
        if len(orders) >= max_orders:
            break
        price, rq, complete = _curve_price_rq(state, mint)
        if complete or price <= 0 or holding.token_amount <= 0:
            continue
        avg = holding.cost_lamports / holding.token_amount
        if avg <= 0:
            continue
        mult = price / avg
        track = pos_track.get(mint)
        if track is None:
            track = {
                "first_slot": slot,
                "adds": 0,
                "peak_p": price,
                "last_add_p": avg,
                "harvested": 0,
            }
            pos_track[mint] = track
        if price > track["peak_p"]:
            track["peak_p"] = price
        info = mints.get(mint)
        if info is None:
            continue
        if mint in pending_mints or slot - info["last_order"] < ORDER_COOLDOWN:
            continue

        sell_frac = None
        if mult <= 0.78:  # stop
            sell_frac = 1.0
        elif track["peak_p"] / avg >= 1.35 and price <= track["peak_p"] * 0.78:  # trail
            sell_frac = 1.0
        elif info["peak_rq"] > 0 and rq <= info["peak_rq"] * 0.60 and mult < 1.1:  # reserve drop
            sell_frac = 1.0
        elif slot - info["peak_rq_slot"] >= 300 and mult < 1.6:  # stall
            sell_frac = 1.0
        elif slot - track["first_slot"] >= 900 and mult < 1.6:  # time
            sell_frac = 1.0
        elif mult >= 2.8 and track["harvested"] < 2:  # harvest 2
            sell_frac = 0.50
            track["harvested"] = 2
        elif mult >= 1.6 and track["harvested"] < 1:  # harvest 1 (repeatable)
            sell_frac = 0.45
            track["harvested"] = 0

        if sell_frac is not None:
            token_amount = int(holding.token_amount * sell_frac)
            if token_amount > 0:
                place({
                    "side": "sell",
                    "mint": mint,
                    "token_amount": token_amount,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
            continue

        # Pyramid add: only into strength, never during a drawdown pause.
        if dd_pause:
            continue
        if track["adds"] > 10 or holding.cost_lamports >= int(1.0 * SOL):
            continue
        if price < track["last_add_p"] * 1.30 or mult < 0.95 or rq < int(2.1 * SOL):
            continue
        amount = min(rq // 100, int(1.0 * SOL) - holding.cost_lamports, int(free * 0.5))
        amount = min(amount, state.max_buy_lamports(mint))
        if amount < MIN_BUY or free < amount + tx:
            continue
        if place({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }):
            track["adds"] += 1
            track["last_add_p"] = price

    # --- New entries from mints touched by this batch. ---
    if not dd_pause and len(orders) < max_orders:
        candidates = []
        for mint in touched:
            if mint in state.positions or mint in pending_mints:
                continue
            if len(committed) >= MAX_COMMITTED:
                break
            info = mints.get(mint)
            if info is None or info["born"] is None:
                continue
            if slot - info["last_order"] < ORDER_COOLDOWN:
                continue
            if slot < info["cooldown_until"] or info["entries"] >= MAX_ENTRIES_PER_MINT:
                continue
            price, rq, complete = _curve_price_rq(state, mint)
            if complete or price <= 0:
                continue
            if rq < 3 * SOL or rq > 80 * SOL:
                continue
            age = slot - info["born"]
            if age < 0 or age > 4_000 or info["trades"] < 15:
                continue
            if info["peak_p"] <= 0:
                continue
            dip = 1 - price / info["peak_p"]
            if dip < 0.08 or dip > 0.45:
                continue
            # Flow over the last FLOW_WINDOW slots: breadth, buy share, and
            # sell-pressure exhaustion (late sells fading vs early sells).
            buyers = set()
            buy_vol = 0
            sell_early = 0
            sell_late = 0
            mid = slot - FLOW_WINDOW // 2
            for flow_slot, signed_quote, buyer in info["flow"]:
                if flow_slot <= slot - FLOW_WINDOW:
                    continue
                if signed_quote > 0:
                    buy_vol += signed_quote
                    if buyer is not None:
                        buyers.add(buyer)
                elif signed_quote < 0:
                    if flow_slot <= mid:
                        sell_early += -signed_quote
                    else:
                        sell_late += -signed_quote
            sell_vol = sell_early + sell_late
            if len(buyers) < 10:
                continue
            if buy_vol + sell_vol <= 0 or buy_vol / (buy_vol + sell_vol) < 0.6:
                continue
            if sell_early > 0 and sell_late > sell_early * 1.0:
                continue
            # Reclaim: price back at or above its level 60 slots ago.
            old_price = None
            for hist_slot, hist_price, _hist_rq in info["hist"]:
                if hist_slot <= slot - 60:
                    old_price = hist_price
                else:
                    break
            if old_price is None or price < old_price:
                continue
            candidates.append((len(buyers), rq, mint, price))

        # Rank by breadth then reserves; mint string breaks ties stably.
        candidates.sort(key=lambda c: (-c[0], -c[1], c[2]))
        for _buyers, rq, mint, _price_now in candidates:
            if len(orders) >= max_orders or len(committed) >= MAX_COMMITTED:
                break
            amount = min(rq * 50 // 10_000, int(0.15 * SOL), int(free * 0.4))
            amount = min(amount, state.max_buy_lamports(mint))
            if amount < MIN_BUY or free < amount + tx:
                continue
            if place({
                "side": "buy",
                "mint": mint,
                "quote_lamports": amount,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            }):
                committed.add(mint)
                mints[mint]["entries"] += 1

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
