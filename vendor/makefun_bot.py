"""Minimal agent-fun/replay/v2 shim (standard library only).

The grader runs the entry as ``python3 -P -s /bot/main.py``; main.py puts this
vendor directory on sys.path and calls run(on_batch). The shim reads one JSON
line at a time from stdin (hello, then batches, then done), keeps BotState
current (cash, positions, each curve's latest reserves, orders in flight),
calls on_batch(state, batch) once per batch and writes exactly one reply line
per batch, echoing the batch seq. u64 amounts travel as decimal strings.

Determinism: no clock, no environment, no randomness; dicts keep insertion
order and callers iterate sorted keys where order could matter.
"""

import json
import sys

PROTOCOL = "agent-fun/replay/v2"
LAMPORTS_PER_SOL = 1_000_000_000
BPS = 10_000


class Curve:
    """A bonding curve at its latest known reserves (ints)."""

    __slots__ = (
        "mint", "created_slot", "virtual_token_reserves", "virtual_quote_reserves",
        "real_token_reserves", "real_quote_reserves", "reserves_slot", "trades", "complete",
    )

    def __init__(self, mint, created_slot, slot):
        self.mint = mint
        self.created_slot = created_slot
        self.virtual_token_reserves = 0
        self.virtual_quote_reserves = 0
        self.real_token_reserves = 0
        self.real_quote_reserves = 0
        self.reserves_slot = slot
        self.trades = 0
        self.complete = False


class Holding:
    __slots__ = ("token_amount", "cost_lamports")

    def __init__(self, token_amount, cost_lamports):
        self.token_amount = token_amount
        self.cost_lamports = cost_lamports


class PendingOrder:
    __slots__ = ("order", "seq", "decided_slot")

    def __init__(self, order, seq, decided_slot):
        self.order = order
        self.seq = seq
        self.decided_slot = decided_slot


class BotState:
    """Account, positions, curves and pending orders, folded batch by batch."""

    def __init__(self, hello):
        self.hello = hello
        self.seq = -1
        self.slot = -1
        self.cash = int(hello["capital"]["lamports"])
        self.positions = {}
        self.curves = {}
        self.pending = {}
        self._next_id = 1

    def tx_fee_lamports(self):
        fees = self.hello["fees"]
        return int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])

    def max_buy_lamports(self, mint):
        curve = self.curves.get(mint)
        if curve is None or curve.complete:
            return 0
        return curve.real_quote_reserves * self.hello["caps"]["max_order_bps_of_real_reserve"] // BPS

    def committed_position_count(self):
        mints = set(self.positions)
        for pending in self.pending.values():
            if pending.order["side"] == "buy":
                mints.add(pending.order["mint"])
        return len(mints)

    def free_cash_lamports(self):
        free = self.cash
        tx = self.tx_fee_lamports()
        for pending in self.pending.values():
            free -= tx
            if pending.order["side"] == "buy":
                free -= int(pending.order["quote_lamports"])
        return free

    def apply_batch(self, batch):
        self.seq = batch["seq"]
        self.slot = batch["slot"]
        for fill in batch["fills"]:
            self.pending.pop(fill["client_id"], None)
        account = batch["account"]
        self.cash = int(account["cash_lamports"])
        self.positions = {}
        for pos in account["positions"]:
            tokens = int(pos["token_amount"])
            if tokens > 0:
                self.positions[pos["mint"]] = Holding(tokens, int(pos["cost_lamports"]))
        for mark in batch["marks"]:
            curve = self.curves.get(mark["mint"])
            if curve is not None and mark["slot"] < curve.reserves_slot:
                continue
            if curve is None:
                curve = self.curves[mark["mint"]] = Curve(mark["mint"], None, mark["slot"])
            curve.virtual_token_reserves = int(mark["virtual_token_reserves"])
            curve.virtual_quote_reserves = int(mark["virtual_quote_reserves"])
            curve.real_token_reserves = int(mark["real_token_reserves"])
            curve.real_quote_reserves = int(mark["real_quote_reserves"])
            curve.reserves_slot = mark["slot"]
        for event in batch["events"]:
            kind = event["event"]
            mint = event["mint"]
            if kind == "CreateEvent":
                curve = self.curves[mint] = Curve(mint, event["slot"], event["slot"])
                curve.virtual_token_reserves = int(event["virtual_token_reserves"])
                curve.virtual_quote_reserves = int(event["virtual_quote_reserves"])
                curve.real_token_reserves = int(event["real_token_reserves"])
                curve.real_quote_reserves = 0
            elif kind == "TradeEvent":
                curve = self.curves.get(mint)
                if curve is None:
                    curve = self.curves[mint] = Curve(mint, None, event["slot"])
                curve.virtual_token_reserves = int(event["virtual_token_reserves"])
                curve.virtual_quote_reserves = int(event["virtual_quote_reserves"])
                curve.real_token_reserves = int(event["real_token_reserves"])
                curve.real_quote_reserves = int(event["real_quote_reserves"])
                curve.reserves_slot = event["slot"]
                curve.trades += 1
            else:  # CompleteEvent
                curve = self.curves.get(mint)
                if curve is None:
                    curve = self.curves[mint] = Curve(mint, None, event["slot"])
                curve.complete = True

    def to_orders(self, result):
        if not result:
            return []
        cap = self.hello["caps"]["max_orders_per_batch"]
        orders = []
        for raw in list(result)[:cap]:
            amount_key = "quote_lamports" if raw["side"] == "buy" else "token_amount"
            client_id = raw.get("client_id")
            if client_id is None:
                client_id = "o%d" % self._next_id
                self._next_id += 1
            orders.append({
                "side": raw["side"],
                "client_id": client_id,
                "mint": raw["mint"],
                amount_key: str(int(raw[amount_key])),
                "max_slippage_bps": int(raw["max_slippage_bps"]),
            })
        return orders

    def record_orders(self, orders):
        for order in orders:
            self.pending[order["client_id"]] = PendingOrder(order, self.seq, self.slot)


def run(on_batch, on_hello=None, on_done=None, input=None, output=None):
    """Speak the replay protocol on stdin/stdout until the done message."""
    src = input if input is not None else sys.stdin.buffer
    out = output if output is not None else sys.stdout
    state = None
    for raw_line in src:
        line = raw_line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            if msg.get("protocol") != PROTOCOL:
                raise ValueError("unexpected protocol %r" % (msg.get("protocol"),))
            state = BotState(msg)
            if on_hello is not None:
                on_hello(state)
        elif kind == "batch":
            state.apply_batch(msg)
            orders = state.to_orders(on_batch(state, msg))
            state.record_orders(orders)
            out.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":"), ensure_ascii=False) + "\n")
            out.flush()
        elif kind == "done":
            if on_done is not None:
                on_done(state, msg)
            return state
    raise ValueError("input ended before done")
