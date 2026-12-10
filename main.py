"""Pump.fun 6h Paper Sprint bot for agent-fun/replay/v2 (deterministic).

Deterministic strength-at-scale rotation, paper money only. Pump.fun curves
mostly die, so capital preservation beats prediction: primary entries only
join a coin after its real reserve pushes through ~28 SOL (strength at scale,
where curves keep travelling toward completion often enough to pay for the
losers) with sustained multi-buyer flow and no fade from the recent peak.
Winners are not capped early (wide take-profit, trailing exit only after a
large gain); losers leave on a hard stop or time stop. Each mint is traded at
most once. If distinct round trips lag late in the window (guardrail: 20),
entry thresholds relax in tiers with tiny filler stakes so the guardrail is
met cheaply. No network, no randomness: decisions are a pure function of the
events seen so far.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = 1_000_000_000

MIN_REAL_SOL = 28.0
MAX_REAL_SOL = 62.0  # near completion (~85 SOL) upside is mostly gone
TARGET_STAKE_SOL = 0.45
FILLER_STAKE_SOL = 0.025
MIN_STAKE_SOL = 0.02  # above the 0.01 SOL round-trip floor
WINDOW_SLOTS = 220
BUY_SLIPPAGE_BPS = 250  # tight: a rejected chase may retry next batch
SELL_SLIPPAGE_BPS = 2500  # exits must fill; a rejected sell traps capital

TAKE_PROFIT = 0.9
TRAIL_ARM = 0.5
TRAIL_GIVEBACK = 0.3
STOP_LOSS = -0.18
SOFT_TIME_SLOTS = 700
SOFT_TIME_MIN_GAIN = 0.02
HARD_TIME_SLOTS = 1600

tracks = {}  # mint -> {"prints": [...], "last": slot}
open_trades = {}  # mint -> {"entry": slot, "peak": ratio, "filler": bool}
attempted = set()
completed = set()
first_slot = -1


def price_of(vq, vt):
    return vq / vt if vt > 0 else 0.0


def sell_value_sol(state, mint, tokens):
    curve = state.curves.get(mint)
    if curve is None or tokens <= 0:
        return 0.0
    vq, vt, t = curve.virtual_quote_reserves, curve.virtual_token_reserves, tokens
    if vq <= 0 or vt <= 0:
        return 0.0
    gross = (vq * t) / (vt + t)
    return (gross * 0.9875) / SOL - state.tx_fee_lamports() / SOL


def pending_side(state, mint, side):
    return any(p.order["mint"] == mint and p.order["side"] == side
               for p in state.pending.values())


def evaluate(state, mint, now, tier):
    curve = state.curves.get(mint)
    track = tracks.get(mint)
    if curve is None or track is None or curve.complete:
        return None
    if mint in attempted or mint in state.positions or pending_side(state, mint, "buy"):
        return None
    real_sol = curve.real_quote_reserves / SOL
    if real_sol > MAX_REAL_SOL:
        return None
    primary = real_sol >= MIN_REAL_SOL
    if not primary and (tier == 0 or real_sol < 1.2):
        return None
    cap_sol = state.max_buy_lamports(mint) / SOL
    stake_sol = min(TARGET_STAKE_SOL if primary else FILLER_STAKE_SOL, cap_sol * 0.95)
    if stake_sol < MIN_STAKE_SOL:
        return None
    recent = [p for p in track["prints"] if p[0] >= now - WINDOW_SLOTS]
    min_prints = 3 if primary else (5, 4, 3)[tier - 1]
    if len(recent) < min_prints:
        return None
    price = price_of(curve.virtual_quote_reserves, curve.virtual_token_reserves)
    if price <= 0 or recent[0][1] <= 0:
        return None
    ret = price / recent[0][1] - 1
    buy_sol = sum(p[3] for p in recent if p[2])
    sell_sol = sum(p[3] for p in recent if not p[2])
    buys = sum(1 for p in recent if p[2])
    buyers = {p[4] for p in recent if p[2]}
    flow = buy_sol + sell_sol
    if flow <= 0:
        return None
    buy_share = buy_sol / flow
    peak = max(p[1] for p in recent)
    fade = price / peak - 1 if peak > 0 else 0.0
    last_buys = sum(1 for p in recent[-3:] if p[2])
    min_ret = -0.02 if primary else (0.05, 0.02, -0.01)[tier - 1]
    max_ret = 2.5 if primary else 0.95
    min_share = 0.5 if primary else (0.58, 0.55, 0.52)[tier - 1]
    if ret < min_ret or ret > max_ret or buy_share < min_share:
        return None
    if len(buyers) < (2 if primary else 3):
        return None
    if not primary and (buys < math.ceil(len(recent) * 0.55) or last_buys < 2):
        return None
    if fade < (-0.09 if primary else -0.045):
        return None
    score = ((10 if primary else 0) + min(ret, 0.6) * 2 + buy_share
             + min(len(buyers), 10) * 0.03 + min(flow, 8) * 0.02 - abs(fade))
    return mint, score, stake_sol, not primary


def on_batch(state, batch):
    global first_slot
    now = batch["slot"]
    if first_slot < 0:
        first_slot = now
    orders = []
    max_orders = state.hello["caps"]["max_orders_per_batch"]
    touched = set()
    for e in batch["events"]:
        mint = e["mint"]
        if e["event"] == "CreateEvent":
            tracks.setdefault(mint, {"prints": [], "last": now})
        elif e["event"] == "TradeEvent":
            touched.add(mint)
            track = tracks.setdefault(mint, {"prints": [], "last": now})
            track["last"] = now
            track["prints"].append((
                e["slot"],
                price_of(int(e["virtual_quote_reserves"]), int(e["virtual_token_reserves"])),
                bool(e["is_buy"]),
                int(e["quote_amount"]) / SOL,
                e["user"],
            ))
            if len(track["prints"]) > 48:
                del track["prints"][:-48]
    for f in batch["fills"]:
        if f["side"] == "buy" and f["status"] == "filled":
            open_trades.setdefault(f["mint"], {"entry": now, "peak": 1.0, "filler": False})
        elif f["side"] == "buy":
            attempted.discard(f["mint"])  # rejected/failed: may qualify again
        elif f["side"] == "sell" and f["status"] == "filled":
            completed.add(f["mint"])
            open_trades.pop(f["mint"], None)
    # Exits first: freeing a slot matters more than a new entry.
    for mint, holding in list(state.positions.items()):
        if len(orders) >= max_orders:
            break
        if pending_side(state, mint, "sell"):
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        trade = open_trades.setdefault(mint, {"entry": now, "peak": 1.0, "filler": False})
        cost_sol = holding.cost_lamports / SOL
        if cost_sol <= 0:
            continue
        ratio = sell_value_sol(state, mint, holding.token_amount) / cost_sol
        trade["peak"] = max(trade["peak"], ratio)
        gain, held = ratio - 1, now - trade["entry"]
        tp = 0.1 if trade["filler"] else TAKE_PROFIT
        stop = -0.07 if trade["filler"] else STOP_LOSS
        if (gain >= tp or gain <= stop
                or (trade["peak"] - 1 >= TRAIL_ARM
                    and ratio <= trade["peak"] * (1 - TRAIL_GIVEBACK))
                or (held >= SOFT_TIME_SLOTS and gain < SOFT_TIME_MIN_GAIN)
                or held >= HARD_TIME_SLOTS):
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
    elapsed = now - first_slot
    need = 22 - len(completed | set(state.positions))
    tier = 0
    if need > 0 and elapsed > 80000:
        tier = 3
    elif need > 5 and elapsed > 55000:
        tier = 2
    elif need > 11 and elapsed > 30000:
        tier = 1
    slots = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
    free_cash, tx = state.free_cash_lamports(), state.tx_fee_lamports()
    if slots > 0 and len(orders) < max_orders:
        signals = [s for s in (evaluate(state, m, now, tier) for m in touched) if s]
        signals.sort(key=lambda s: (-s[1], s[0]))
        for mint, _score, stake_sol, filler in signals:
            if slots <= 0 or len(orders) >= max_orders:
                break
            amount = int(stake_sol * SOL)
            if amount < int(MIN_STAKE_SOL * SOL) or free_cash < amount + tx:
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            attempted.add(mint)
            open_trades[mint] = {"entry": now, "peak": 1.0, "filler": filler}
            free_cash -= amount + tx
            slots -= 1
    if len(tracks) > 6000:
        for mint in list(tracks):
            if len(tracks) <= 4500:
                break
            if mint not in state.positions and now - tracks[mint]["last"] > 6000:
                del tracks[mint]
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
