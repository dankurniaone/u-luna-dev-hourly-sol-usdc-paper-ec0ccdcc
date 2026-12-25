"""Hourly paper-trading bot: dip-buying inside an intact trend, trailing exit.

Mechanism, in one paragraph: this is not a momentum rotation. It never buys
the strongest asset just because it is strong. It waits for an asset whose
slow trend is still intact (fast EMA above slow EMA, price near or above the
slow EMA, 24h return not deeply negative) and whose price has pulled back
below its 20h mean, then buys that dip with volatility-scaled size. A SOL
market gate stands the bot aside when SOL itself is breaking down, and a
smaller core sleeve holds least-extended names in a clear uptrend so a
steady rally does not leave the book in cash. It sells
when the pullback has reverted (price back above the mean with a gain), when
a trailing stop gives back part of a good move, on a hard stop, on a trend
break, or after a time stop. SOL and JITOSOL are treated as one risk group
so the book does not quietly double up on the same beta. A small-size
fallback schedule guarantees trading activity (the guardrail needs at least
8 trades in 72 bars) even if no dip ever qualifies, for example in a
straight-line rally or a straight-line selloff where the trend filter keeps
the bot in cash.

Paper trading only. No network, no clock, no randomness: every decision is
a deterministic function of the bars received so far, so two runs over the
same window produce byte-identical order logs. Orders decided on one bar
fill at the next bar's open under the harness model (fee, slippage and pool
impact), and buys in a reply are sized only from cash already on hand, never
from sells in the same reply.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- parameters (chosen for robustness across neighbouring values, not tuned
# --- to a single dev print; see README for the dev numbers) -----------------
FAST_EMA = 8
SLOW_EMA = 32
MEAN_HOURS = 20
DIP_MIN = 0.002          # price at least 0.2% below its 20h mean
DIP_MAX = 0.035          # ...but not more than 3.5% below (that is a break)
RET3_DIP = -0.012        # or a 3h drop of 1.2% while below the mean
TREND_EMA_TOL = 1.0    # fast EMA must be above slow EMA
TREND_PRICE_TOL = 0.995  # price may sit 0.5% under slow EMA and still pass
RET24_FLOOR = -0.03      # 24h return worse than -3% is a downtrend, stand aside
KNIFE_1H = -0.025        # do not catch a bar that just fell more than 2.5%
VOL_MIN = 0.002          # hourly return stdev band worth trading
VOL_MAX = 0.020
BASE_WEIGHT = 0.22       # target weight before volatility scaling
MAX_WEIGHT = 0.23        # hard cap per symbol (harness cap is 25%)
MAX_POSITIONS = 5
MAX_BUYS_PER_BAR = 2
COOLDOWN_BARS = 3        # bars to wait before re-entering a symbol just sold
TAKE_PROFIT = 0.040
REVERT_DIST = 0.012      # price 1.2% above the mean: reversion is done
REVERT_MIN_GAIN = 0.004
TRAIL_ARM = 0.020        # trailing stop arms after a 2% peak gain
TRAIL_GIVEBACK = 0.016   # ...and exits after giving back 1.6 points
STOP_LOSS = -0.025
TREND_BREAK = 0.97       # price 3% under slow EMA with a loss: exit
TIME_STOP = 36           # hours
LAST_ENTRY_IDX = 64      # no fresh dip entries in the last 10 scored bars
FLATTEN_IDX = 70         # start closing everything near the end
FALLBACK_WEIGHT = 0.07   # small size for guardrail-insurance trades
FALLBACK_EXIT_AGE = 5
SLIPPAGE_BPS = 300

# SOL and JITOSOL move together; hold at most one of the pair.
GROUPS = {"SOL": "sol", "JITOSOL": "sol"}
# Fallback candidates, most liquid / least jumpy first.
FALLBACK_ORDER = ["SOL", "WETH", "JITOSOL", "RAY", "WIF", "POPCAT", "FARTCOIN"]

history = {}       # symbol -> list of closes (floats, ratios only)
meta = {}          # symbol -> {"entry_idx", "entry_close", "peak_gain", "fallback"}
last_exit_idx = {} # symbol -> scored index when a sell was placed
orders_placed = 0


def ema(values, span):
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1.0 - k)
    return out


def features(closes):
    """Trend / dip / volatility snapshot, or None without enough history."""
    if len(closes) < SLOW_EMA + 1:
        return None
    window = closes[-64:]
    price = closes[-1]
    mean20 = sum(closes[-MEAN_HOURS:]) / MEAN_HOURS
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(len(closes) - 24, len(closes))]
    mu = sum(rets) / len(rets)
    vol = math.sqrt(sum((r - mu) ** 2 for r in rets) / len(rets))
    return {
        "price": price,
        "ema_fast": ema(window, FAST_EMA),
        "ema_slow": ema(window, SLOW_EMA),
        "dist_mean": price / mean20 - 1.0,
        "ret1": price / closes[-2] - 1.0,
        "ret3": price / closes[-4] - 1.0,
        "ret24": price / closes[-25] - 1.0,
        "vol": vol,
    }


def trend_intact(f):
    return (
        f["ema_fast"] > f["ema_slow"] * TREND_EMA_TOL
        and f["price"] > f["ema_slow"] * TREND_PRICE_TOL
        and f["ret24"] > RET24_FLOOR
    )


def is_dip(f):
    below = -DIP_MAX <= f["dist_mean"] <= -DIP_MIN
    sharp_pullback = f["ret3"] <= RET3_DIP and f["dist_mean"] < 0.0
    return (below or sharp_pullback) and f["ret1"] > KNIFE_1H


def on_batch(state, batch):
    global orders_placed
    for bar in batch["bars"]:
        history.setdefault(bar["symbol"], []).append(float(int(bar["c"])))
    if state.warming_up:
        return []

    idx = state.seq - state.warmup_bars  # scored-bar index, 0-based
    feats = {}
    for symbol in sorted(history):
        f = features(history[symbol])
        if f is not None:
            feats[symbol] = f

    # Market gate: alt dips while SOL itself is breaking down are usually
    # falling knives, not pullbacks. Dip entries need SOL roughly stable;
    # core participation needs SOL actually trending up.
    sol = feats.get("SOL")
    market_dip_ok = sol is None or (
        sol["ema_fast"] > sol["ema_slow"] * 0.998 and sol["ret24"] > -0.02
    )
    market_core_ok = sol is None or (
        sol["ema_fast"] > sol["ema_slow"] * 1.002 and sol["ret24"] > 0.0
    )

    orders = []
    held = set(state.positions)
    selling = set()

    # Drop stale metadata for buys that never filled.
    for symbol in list(meta):
        if symbol not in held and idx - meta[symbol]["entry_idx"] > 2:
            del meta[symbol]

    # --- exits first -------------------------------------------------------
    for symbol in sorted(held):
        f = feats.get(symbol)
        m = meta.setdefault(
            symbol,
            {"entry_idx": idx, "entry_close": f["price"] if f else 1.0,
             "peak_gain": 0.0, "fallback": False},
        )
        holding = state.positions[symbol]
        value = state.value(symbol, holding.qty)
        gain = value / holding.cost - 1.0 if holding.cost > 0 else 0.0
        m["peak_gain"] = max(m["peak_gain"], gain)
        age = idx - m["entry_idx"]

        exit_now = False
        if idx >= FLATTEN_IDX:
            exit_now = True
        elif gain >= TAKE_PROFIT or gain <= STOP_LOSS:
            exit_now = True
        elif f is not None and f["dist_mean"] >= REVERT_DIST and gain >= REVERT_MIN_GAIN:
            exit_now = True
        elif m["peak_gain"] >= TRAIL_ARM and gain <= m["peak_gain"] - TRAIL_GIVEBACK:
            exit_now = True
        elif f is not None and f["price"] < f["ema_slow"] * TREND_BREAK and gain < 0.0:
            exit_now = True
        elif m["fallback"] and age >= FALLBACK_EXIT_AGE and gain > -0.015:
            exit_now = True
        elif age >= TIME_STOP:
            exit_now = True

        if exit_now:
            orders.append({
                "side": "sell",
                "symbol": symbol,
                "qty": holding.qty,
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            selling.add(symbol)
            last_exit_idx[symbol] = idx
            meta.pop(symbol, None)

    # --- entries -----------------------------------------------------------
    # Buys are funded only by cash already settled; sells above do not count.
    cash = state.cash
    equity = max(state.equity, 1)
    open_slots = MAX_POSITIONS - len(held - selling)
    held_groups = {GROUPS[s] for s in held - selling if s in GROUPS}
    buys = 0

    def place_buy(symbol, weight, fallback):
        nonlocal cash, buys
        global orders_placed
        notional = int(equity * weight)
        notional = min(notional, state.weight_room(symbol) * 98 // 100)
        notional = min(notional, cash * 95 // 100)
        if notional < 2_000_000:  # below a sensible size vs the 1 USDC minimum
            return False
        orders.append({
            "side": "buy",
            "symbol": symbol,
            "notional_quote_units": notional,
            "max_slippage_bps": SLIPPAGE_BPS,
        })
        cash -= notional
        buys += 1
        orders_placed += 1
        meta[symbol] = {
            "entry_idx": idx,
            "entry_close": feats[symbol]["price"],
            "peak_gain": 0.0,
            "fallback": fallback,
        }
        if symbol in GROUPS:
            held_groups.add(GROUPS[symbol])
        return True

    if idx <= LAST_ENTRY_IDX and open_slots > 0:
        candidates = []
        for symbol in sorted(feats):
            f = feats[symbol]
            if symbol in held or symbol in selling:
                continue
            if GROUPS.get(symbol) in held_groups:
                continue
            if idx - last_exit_idx.get(symbol, -100) <= COOLDOWN_BARS:
                continue
            if not (VOL_MIN <= f["vol"] <= VOL_MAX):
                continue
            if trend_intact(f) and is_dip(f) and market_dip_ok:
                # Rank deeper dips in calmer names first; trend strength breaks ties.
                score = -f["dist_mean"] / max(f["vol"], 0.003)
                score += 2.0 * (f["ema_fast"] / f["ema_slow"] - 1.0)
                candidates.append((-score, symbol))
        for _, symbol in sorted(candidates):
            if buys >= MAX_BUYS_PER_BAR or buys >= open_slots:
                break
            vol_scale = min(1.15, max(0.55, 0.007 / max(feats[symbol]["vol"], 0.001)))
            place_buy(symbol, min(MAX_WEIGHT, BASE_WEIGHT * vol_scale), fallback=False)

        # Participation sleeve: a dip-only book cannot keep up with
        # buy-and-hold in a steady rally, and the prize needs beating it.
        # When the trend is clearly up and price is not stretched above its
        # mean, hold a smaller core position instead of waiting for a dip
        # that may not come. Least-extended names first, never the hottest.
        if buys < MAX_BUYS_PER_BAR and buys < open_slots:
            core = []
            for symbol in sorted(feats):
                f = feats[symbol]
                if symbol in held or symbol in selling or symbol in meta:
                    continue
                if GROUPS.get(symbol) in held_groups:
                    continue
                if idx - last_exit_idx.get(symbol, -100) <= COOLDOWN_BARS:
                    continue
                if not (VOL_MIN <= f["vol"] <= VOL_MAX):
                    continue
                clear_uptrend = (
                    f["ema_fast"] > f["ema_slow"] * 1.006
                    and f["price"] > f["ema_slow"]
                    and f["ret24"] > 0.02
                )
                not_extended = -0.002 <= f["dist_mean"] <= 0.006
                if clear_uptrend and not_extended and market_core_ok and f["ret1"] > KNIFE_1H:
                    core.append((f["dist_mean"], symbol))
            for _, symbol in sorted(core):
                if buys >= MAX_BUYS_PER_BAR or buys >= open_slots:
                    break
                vol_scale = min(1.15, max(0.55, 0.007 / max(feats[symbol]["vol"], 0.001)))
                place_buy(symbol, 0.13 * vol_scale, fallback=False)

    # --- guardrail insurance ----------------------------------------------
    # Pace check: enough orders must be placed well before the window ends
    # that the 8-trade minimum is met even if some fills are rejected.
    if idx < 12:
        needed = 0
    elif idx < 24:
        needed = 3
    elif idx < 36:
        needed = 5
    elif idx < 48:
        needed = 7
    else:
        needed = 10  # target above the 8-trade guardrail, in case a fill rejects
    # If the book is full but the pace is unmet late in the window, closing
    # the oldest position both counts as a trade and frees a slot.
    if (
        orders_placed + len(selling) < needed
        and idx >= 40
        and len(held - selling) + buys >= MAX_POSITIONS
        and held - selling
    ):
        oldest = min(
            held - selling,
            key=lambda s: (meta.get(s, {}).get("entry_idx", idx), s),
        )
        orders.append({
            "side": "sell",
            "symbol": oldest,
            "qty": state.positions[oldest].qty,
            "max_slippage_bps": SLIPPAGE_BPS,
        })
        selling.add(oldest)
        last_exit_idx[oldest] = idx
        meta.pop(oldest, None)
    if (
        orders_placed + len(selling) < needed
        and idx <= LAST_ENTRY_IDX
        and buys < MAX_BUYS_PER_BAR
        and len(held - selling) + buys < MAX_POSITIONS
    ):
        for symbol in FALLBACK_ORDER:
            if symbol not in feats or symbol in held or symbol in selling:
                continue
            if GROUPS.get(symbol) in held_groups:
                continue
            # Skip a name in free fall, unless late pace pressure leaves
            # no choice; a tiny trade still beats missing the guardrail.
            if feats[symbol]["ret24"] < (-0.20 if idx >= 48 else -0.10):
                continue
            # In an intact trend this insurance trade is also a real core
            # position, so size it up and let the normal exits manage it.
            # In a downtrend it stays small and leaves quickly.
            if trend_intact(feats[symbol]) and feats[symbol]["dist_mean"] < 0.01:
                placed = place_buy(symbol, 0.12, fallback=False)
            else:
                placed = place_buy(symbol, FALLBACK_WEIGHT, fallback=True)
            if placed:
                break

    orders_placed += len(selling)
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
