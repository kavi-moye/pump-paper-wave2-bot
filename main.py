"""Pump.fun paper sprint bot: second-wave flow momentum (paper only).

Strategy, tuned on the kit's published dev replay:
  * Only coins that already attracted real money (real quote reserve
    >= 15 SOL) and are 150-1500 slots old -- past the launch lottery,
    still in their second wave.
  * Require genuine flow: >= 6 SOL of buys in the last 300 slots from
    >= 8 distinct wallets, sells under half of buys, and price up
    0-50% over the same window (strength, not a vertical blow-off).
  * Size 0.15 SOL (never above the harness 1%-of-reserve cap),
    take profit +30%, stop -12%, trailing stop 10% once +12% up,
    time stop 1500 slots.
  * Guardrail pacing: the final needs round trips on >= 20 coins, so
    if distinct completed coins fall behind one per 1800 slots, take
    minimum-size (0.011 SOL) round trips on the most liquid stable
    coins instead. That insurance costs roughly the round-trip fees.

Speaks agent-fun/replay/v2 on stdin/stdout. Deterministic: no clock,
no randomness, no network, no real funds -- paper replay only.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000
MIN_BUY = 11_000_000            # just above the 0.01 SOL guardrail leg
SIZE = 150_000_000              # 0.15 SOL primary size
RMIN = 15 * LAMPORTS
AGE_MIN, AGE_MAX = 150, 1500
FLOW_SLOTS = 300
BUY_MIN = 6 * LAMPORTS
USERS_MIN = 8
TP, SL, HOLD = 0.30, 0.12, 1500
TRAIL_ARM, TRAIL = 0.12, 0.10
COOLDOWN = 1500
PACE_SLOTS = 1800               # one distinct round trip per this many slots
PACE_TARGET = 24


class Coin:
    __slots__ = ("vt", "vq", "rq", "created", "complete", "trades",
                 "flow", "hist")

    def __init__(self, slot):
        self.vt = self.vq = self.rq = 0
        self.created = None
        self.complete = False
        self.trades = 0
        self.flow = deque()     # (slot, is_buy, lamports, user)
        self.hist = deque()     # (slot, price)

    @property
    def price(self):
        return self.vq / self.vt if self.vt else 0.0


class Bot:
    def __init__(self, hello):
        self.caps = hello["caps"]
        self.cash = int(hello["capital"]["lamports"])
        self.coins = {}
        self.positions = {}     # mint -> (tokens, cost)
        self.pending = {}       # client_id -> (side, mint)
        self.entry = {}         # mint -> [entry_slot, peak_price, fallback]
        self.cooldown = {}
        self.done_coins = set()  # distinct mints with a filled sell
        self.bought = {}        # mint -> lamports bought (filled)
        self.seq = 0
        self.start_slot = None
        self.slot = 0

    # -- state updates -------------------------------------------------
    def coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = self.coins[mint] = Coin(slot)
        return c

    def apply(self, batch):
        self.slot = batch["slot"]
        if self.start_slot is None:
            self.start_slot = self.slot
        for f in batch["fills"]:
            self.pending.pop(f["client_id"], None)
            if f["status"] == "filled":
                if f["side"] == "buy":
                    self.bought[f["mint"]] = (self.bought.get(f["mint"], 0)
                                              + int(f["quote_lamports"]))
                elif self.bought.get(f["mint"], 0) >= 10_000_000:
                    self.done_coins.add(f["mint"])
        acct = batch["account"]
        self.cash = int(acct["cash_lamports"])
        self.positions = {p["mint"]: (int(p["token_amount"]),
                                      int(p["cost_lamports"]))
                          for p in acct["positions"]
                          if int(p["token_amount"]) > 0}
        for m in batch["marks"]:
            c = self.coin(m["mint"], m["slot"])
            c.vt = int(m["virtual_token_reserves"])
            c.vq = int(m["virtual_quote_reserves"])
            c.rq = int(m["real_quote_reserves"])
        touched = set()
        for e in batch["events"]:
            mint = e["mint"]
            touched.add(mint)
            c = self.coin(mint, e["slot"])
            kind = e["event"]
            if kind == "CreateEvent":
                c.created = e["slot"]
                c.vt = int(e["virtual_token_reserves"])
                c.vq = int(e.get("virtual_quote_reserves")
                           or e["virtual_sol_reserves"])
                c.rq = 0
            elif kind == "TradeEvent":
                c.vt = int(e["virtual_token_reserves"])
                c.vq = int(e.get("virtual_quote_reserves")
                           or e["virtual_sol_reserves"])
                c.rq = int(e.get("real_quote_reserves")
                           or e["real_sol_reserves"])
                c.trades += 1
                c.flow.append((e["slot"], bool(e["is_buy"]),
                               int(e["sol_amount"]), e.get("user", "")))
            else:
                c.complete = True
            if c.vt:
                c.hist.append((e["slot"], c.price))
            while c.flow and c.flow[0][0] < self.slot - FLOW_SLOTS:
                c.flow.popleft()
            while c.hist and c.hist[0][0] < self.slot - 1200:
                c.hist.popleft()
        return touched

    # -- helpers -------------------------------------------------------
    def pending_mints(self):
        return {mint for _, mint in self.pending.values()}

    def max_buy(self, c):
        cap_bps = self.caps["max_order_bps_of_real_reserve"]
        return c.rq * cap_bps // 10_000

    def price_ago(self, c, back):
        target = self.slot - back
        best = None
        for s, p in c.hist:
            if s <= target:
                best = p
            else:
                break
        return best

    def flow_stats(self, c):
        buy = sell = 0
        users = set()
        for _, is_buy, amt, user in c.flow:
            if is_buy:
                buy += amt
                users.add(user)
            else:
                sell += amt
        return buy, sell, len(users)

    def order(self, side, mint, amount, slip):
        self.seq += 1
        cid = f"w{self.seq}"
        self.pending[cid] = (side, mint)
        key = "quote_lamports" if side == "buy" else "token_amount"
        return {"side": side, "client_id": cid, "mint": mint,
                key: str(int(amount)), "max_slippage_bps": slip}

    # -- decision ------------------------------------------------------
    def decide(self, touched):
        orders = []
        busy = self.pending_mints()
        # exits first
        for mint, (tokens, cost) in list(self.positions.items()):
            c = self.coins.get(mint)
            if c is None or mint in busy:
                continue
            meta = self.entry.setdefault(mint, [self.slot, c.price, False])
            if c.price > meta[1]:
                meta[1] = c.price
            entry_price = cost / tokens if tokens else c.price
            ret = c.price / entry_price - 1 if entry_price else 0.0
            age = self.slot - meta[0]
            if meta[2]:  # fallback pacing trade: leave quickly
                leave = c.complete or ret >= 0.04 or ret <= -0.05 or age >= 500
            else:
                leave = (c.complete or ret >= TP or ret <= -SL
                         or age >= HOLD
                         or (ret > TRAIL_ARM
                             and c.price < meta[1] * (1 - TRAIL)))
            if leave:
                orders.append(self.order("sell", mint, tokens, 800))
                busy.add(mint)
        room = (self.caps["max_open_positions"] - len(self.positions)
                + sum(1 for o in orders if o["side"] == "sell"))
        if room <= 0:
            return orders
        # primary second-wave candidates
        cands = []
        for mint in touched:
            if mint in self.positions or mint in busy:
                continue
            if self.slot < self.cooldown.get(mint, 0):
                continue
            c = self.coins[mint]
            if c.complete or c.created is None or c.rq < RMIN:
                continue
            if not (AGE_MIN <= self.slot - c.created <= AGE_MAX):
                continue
            buy, sell, users = self.flow_stats(c)
            if buy < BUY_MIN or users < USERS_MIN or sell > 0.5 * buy:
                continue
            old = self.price_ago(c, FLOW_SLOTS)
            if not old or not (0.0 <= c.price / old - 1 <= 0.5):
                continue
            cands.append((buy, mint))
        cands.sort(reverse=True)
        for _, mint in cands[:room]:
            c = self.coins[mint]
            size = min(SIZE, self.max_buy(c), self.cash // 4)
            if size >= MIN_BUY:
                orders.append(self.order("buy", mint, size, 600))
                self.entry[mint] = [self.slot, c.price, False]
                self.cooldown[mint] = self.slot + COOLDOWN
                busy.add(mint)
                room -= 1
        # guardrail pacing fallback
        elapsed = self.slot - (self.start_slot or self.slot)
        behind = (len(self.done_coins) < PACE_TARGET
                  and elapsed > PACE_SLOTS * (len(self.done_coins) + 1))
        if behind and room > 0:
            pool = []
            for mint, c in self.coins.items():
                if (mint in self.positions or mint in busy
                        or mint in self.done_coins or c.complete
                        or c.rq < 10 * LAMPORTS or c.trades < 20):
                    continue
                old = self.price_ago(c, FLOW_SLOTS)
                if old and c.price / old - 1 < -0.10:
                    continue  # not into a falling knife
                pool.append((c.rq, mint))
            pool.sort(reverse=True)
            for _, mint in pool[:room]:
                c = self.coins[mint]
                size = min(MIN_BUY, self.max_buy(c))
                if size >= 10_500_000:
                    orders.append(self.order("buy", mint, size, 400))
                    self.entry[mint] = [self.slot, c.price, True]
                    busy.add(mint)
                    room -= 1
                if room <= 0:
                    break
        return orders[: self.caps["max_orders_per_batch"]]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            touched = bot.apply(msg)
            orders = bot.decide(touched)
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
