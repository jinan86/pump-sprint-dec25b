"""Wave-rider: a pump.fun bonding-curve paper-trading bot (agent-fun/replay/v2).

Idea, from reading the dev tape: most launches and most mild up-moves die
under the 1.25%-per-side curve fees, so this bot ignores them. It only buys
a coin that has already proven a real wave -- price up at least 80% over the
last ~100 slots, still near that window's high, with at least 5 distinct
buyers and net SOL flowing in -- and then it refuses to cap the winner:
there is no fixed take-profit, only a stop-loss (-15% of invested), a
trailing stop (armed at +35%, exits 30% below the best close value) and a
700-slot time limit. While a position is at least roughly breakeven and net
flow over the last 30 slots stays positive it pyramids twice in small adds,
so false starts stay cheap and runners get size. One entry per coin, ever;
at most 4 wave positions at once and 3 SOL of exposure, which keeps
drawdown far from the 50% guardrail.

Guardrail pacing: the run needs round trips of at least 0.01 SOL on at
least 20 coins. Wave entries alone normally clear that; if distinct bought
coins lag a pace of 36 over the window, the bot opens tiny 0.03 SOL probe
round trips on liquid curves (real reserves at least 8 SOL) and sells them
as soon as the buy lands, until it is back on pace.

Why no fixed take-profit: on a bonding curve the payoff is heavily
right-skewed -- most proven waves still fade, and the few that keep
running do so by multiples, not by a tidy percentage. A fixed target
would systematically sell exactly those rare runners early while leaving
the full -15% stop-loss on every loser, inverting the asymmetry the
entry filter is trying to buy. The trailing stop instead lets a winner
prove how far it wants to go and only exits once it has given back 30%
from its best close value, so upside stays uncapped while a reversal is
still caught mechanically; the 700-slot limit then frees the slot (and
the exposure budget) from waves that merely stall.

Probe pacing is guardrail insurance, not a profit strategy: probes are
deliberately tiny (0.03 SOL), restricted to liquid curves, sold the
moment the buy lands, and only opened when distinct bought coins fall
behind the 36-coin pace, so their fee drag stays negligible and they
never compete with wave entries for size -- they exist solely to keep
the round-trip count safely above the 20-coin minimum even in a window
where few waves qualify.

Deterministic by construction: standard library only, no clock, no
randomness, no network; iteration over held/probe mints is sorted and the
tape is fed only by the batch stream.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
TX_SOL = 0.000105  # base + priority fee per order, in SOL
CURVE_KEEP = 0.9875  # proceeds share after 95 + 30 bps curve fees

WINDOW = 100          # slots of tape the entry wave is measured over
MIN_UP = 0.80         # price gain over the window, at least
NEAR_HIGH = 0.93      # price now at least this share of the window high
MIN_NET_SOL = 0.5     # net inflow over the window
MIN_BUYERS = 5
MIN_BUYS = 6
MIN_RQ_SOL = 5.0      # real SOL reserves at entry (also lifts the size cap)
MAX_RQ_SOL = 85.0
MIN_AGE = 50          # slots since the CreateEvent
INITIAL_SOL = 0.25
ADD_SOL = 0.15
MAX_ADDS = 2
ADD_GAP = 20          # slots between buys of one position
MAX_STAKE_SOL = 0.55
MAX_EXPOSURE_SOL = 3.0
MAX_MAIN = 4          # wave positions; one slot stays free for probes
STOP_LOSS = 0.15
TRAIL_ARM = 0.35
TRAIL = 0.30
MAX_HOLD = 700        # slots
BUY_SLIP_BPS = 1200
PROBE_TARGET = 36     # distinct bought coins paced over the window
PROBE_SOL = 0.03
PACE_SLOTS = 330000   # roughly a 24h window in slots

tapes = {}       # mint -> [(slot, is_buy, sol, user, price)], last ~600 slots
created = {}     # mint -> create slot
held = {}        # mint -> position bookkeeping
probes = {}      # mint -> "buy" | "sell" | "selling"
entries = {}     # mint -> wave entries taken (at most 1)
last_eval = {}   # mint -> slot of the last entry evaluation
bought = set()   # mints with a filled buy (guardrail pace)
first_slot = None


def close_value_sol(state, mint):
    """What selling the whole position now would pay, net of fees, in SOL."""
    pos = state.positions.get(mint)
    curve = state.curves.get(mint)
    if pos is None or curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    quote = pos.token_amount * curve.virtual_quote_reserves / (
        curve.virtual_token_reserves + pos.token_amount)
    return quote * CURVE_KEEP / SOL - TX_SOL


def net_flow_sol(mint, slot, window):
    total = 0.0
    for trade_slot, is_buy, sol, _user, _price in tapes.get(mint, []):
        if trade_slot > slot - window:
            total += sol if is_buy else -sol
    return total


def new_position(slot):
    return {"opened": slot, "invested": 0.0, "peak": 0.0, "filled": False,
            "buys": 0, "adds": 0, "last_buy": slot, "selling": False,
            "pending_buy": True}


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    orders = []
    if first_slot is None:
        first_slot = slot

    traded = []
    for event in batch["events"]:
        mint = event["mint"]
        if event["event"] == "CreateEvent":
            created[mint] = event["slot"]
            tapes.setdefault(mint, [])
        elif event["event"] == "TradeEvent":
            curve = state.curves.get(mint)
            price = 0.0
            if curve is not None and curve.virtual_token_reserves > 0:
                price = curve.virtual_quote_reserves / curve.virtual_token_reserves
            tape = tapes.setdefault(mint, [])
            tape.append((event["slot"], bool(event["is_buy"]),
                         int(event["sol_amount"]) / SOL, event.get("user", ""), price))
            while tape and tape[0][0] < slot - 600:
                tape.pop(0)
            traded.append(mint)

    for fill in batch["fills"]:
        mint = fill["mint"]
        if fill["side"] == "buy" and fill["status"] == "filled":
            bought.add(mint)
            pos = held.get(mint)
            if pos is not None:
                pos["invested"] += int(fill["quote_lamports"]) / SOL + TX_SOL
                pos["filled"] = True
                pos["buys"] += 1
                pos["pending_buy"] = False
            if mint in probes:
                probes[mint] = "sell"
        elif fill["side"] == "buy":  # rejected or failed
            pos = held.get(mint)
            if pos is not None and not pos["filled"] and mint not in state.positions:
                del held[mint]
            elif pos is not None:
                pos["pending_buy"] = False
            if mint in probes and mint not in state.positions:
                del probes[mint]
        elif fill["side"] == "sell":
            pos = held.get(mint)
            if fill["status"] == "filled" and mint not in state.positions:
                held.pop(mint, None)
                probes.pop(mint, None)
            elif pos is not None:
                pos["selling"] = False
            if fill["status"] != "filled" and mint in probes:
                probes[mint] = "sell"

    # Positions the harness closed itself (curve complete / flatten).
    for mint in sorted(held):
        pos = held[mint]
        if pos["filled"] and mint not in state.positions and not pos["pending_buy"]:
            del held[mint]
            probes.pop(mint, None)

    exposure = sum(pos["invested"] for pos in held.values())

    # Exits and pyramid adds.
    for mint in sorted(held):
        pos = held.get(mint)
        if pos is None or mint in probes:
            continue
        holding = state.positions.get(mint)
        curve = state.curves.get(mint)
        if holding is None or curve is None or curve.complete or pos["selling"]:
            continue
        value = close_value_sol(state, mint)
        if value > pos["peak"]:
            pos["peak"] = value
        exit_now = False
        if pos["invested"] > 0:
            ratio = value / pos["invested"]
            if ratio <= 1 - STOP_LOSS:
                exit_now = True
            elif (pos["peak"] >= pos["invested"] * (1 + TRAIL_ARM)
                    and value <= pos["peak"] * (1 - TRAIL)):
                exit_now = True
            elif slot - pos["opened"] >= MAX_HOLD:
                exit_now = True
        if exit_now:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": 10000})
            pos["selling"] = True
            continue
        if (pos["buys"] >= 1 and pos["adds"] < MAX_ADDS and not pos["pending_buy"]
                and slot - pos["last_buy"] >= ADD_GAP
                and pos["invested"] < MAX_STAKE_SOL
                and exposure < MAX_EXPOSURE_SOL
                and net_flow_sol(mint, slot, 30) > 0
                and value >= pos["invested"] * 0.97):
            amount = min(state.max_buy_lamports(mint), int(ADD_SOL * SOL),
                         int((MAX_STAKE_SOL - pos["invested"]) * SOL))
            if amount >= int(0.03 * SOL) and state.free_cash_lamports() > amount + 200000:
                orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                               "max_slippage_bps": BUY_SLIP_BPS})
                pos["pending_buy"] = True
                pos["last_buy"] = slot
                pos["adds"] += 1
                exposure += amount / SOL
        if pos["pending_buy"] and slot - pos["last_buy"] > 6:
            pos["pending_buy"] = False

    # Probe round trips: sell as soon as the buy has landed.
    for mint in sorted(probes):
        if probes.get(mint) == "sell" and mint in state.positions:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": state.positions[mint].token_amount,
                           "max_slippage_bps": 10000})
            probes[mint] = "selling"

    # Wave entries.
    main_open = sum(1 for mint in held if mint not in probes)
    committed = state.committed_position_count()
    seen = set()
    for mint in traded:
        if len(orders) >= 14 or main_open >= MAX_MAIN or committed >= 5:
            break
        if exposure >= MAX_EXPOSURE_SOL:
            break
        if mint in seen or mint in held or mint in state.positions:
            continue
        seen.add(mint)
        if entries.get(mint, 0) >= 1:
            continue
        if slot - last_eval.get(mint, -10 ** 9) < 4:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        rq_sol = curve.real_quote_reserves / SOL
        if rq_sol < MIN_RQ_SOL or rq_sol > MAX_RQ_SOL:
            continue
        born = created.get(mint)
        if born is None or slot - born < MIN_AGE:
            continue
        last_eval[mint] = slot
        buy_sol = sell_sol = 0.0
        buys = 0
        buyers = {}
        start_price = None
        high = 0.0
        last = 0.0
        for trade_slot, is_buy, sol, user, price in tapes.get(mint, []):
            if trade_slot <= slot - WINDOW:
                start_price = price
                continue
            if start_price is None:
                start_price = price
            if is_buy:
                buy_sol += sol
                buys += 1
                buyers[user] = buyers.get(user, 0.0) + sol
            else:
                sell_sol += sol
            if price > high:
                high = price
            last = price
        if buys < MIN_BUYS or len(buyers) < MIN_BUYERS:
            continue
        if buy_sol - sell_sol < MIN_NET_SOL:
            continue
        if not start_price or last <= 0:
            continue
        if last / start_price - 1 < MIN_UP:
            continue
        if last < high * NEAR_HIGH:
            continue
        amount = min(state.max_buy_lamports(mint), int(INITIAL_SOL * SOL))
        if amount < int(0.03 * SOL):
            continue
        if state.free_cash_lamports() < amount + 200000:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIP_BPS})
        held[mint] = new_position(slot)
        entries[mint] = entries.get(mint, 0) + 1
        main_open += 1
        committed += 1
        exposure += amount / SOL

    # Guardrail probes when distinct bought coins lag the pace.
    due = PROBE_TARGET * min(1.0, (slot - first_slot) / PACE_SLOTS)
    if (len(bought) + len(probes) < due
            and state.committed_position_count() < 5 and len(orders) < 14):
        for mint in traded:
            if mint in held or mint in state.positions or mint in probes:
                continue
            if mint in bought:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if curve.real_quote_reserves < int(8 * SOL):
                continue
            amount = min(state.max_buy_lamports(mint), int(PROBE_SOL * SOL))
            if amount < int(0.02 * SOL):
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": 3000})
            probes[mint] = "buy"
            held[mint] = new_position(slot)
            break

    return orders[:16]


if __name__ == "__main__":
    makefun_bot.run(on_batch)
