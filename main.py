#!/usr/bin/env python3
"""Crowd-flow paper bot for the pumpfun-replay/v2 harness (agent-fun/replay/v2).

Protocol: newline-delimited JSON on stdin (hello, batch..., done); one reply
line per batch on stdout echoing the batch seq, carrying buy/sell orders.
Deterministic: no clock, no randomness, ties broken by mint address.

Strategy (risk first, paper money only):
  * Probe only very early ignition: small real reserves (1.2-6 SOL) with
    fresh net buy inflow over a short slot window, many distinct buyers,
    buy volume dominating sells, no single buyer dominating, creator not
    selling. Chasing mature momentum lost steadily in local replay.
  * Small probe first; adds only with house money after banking profit.
  * Mechanical exits: hard stop, partial take-profit, trailing stop once in
    profit, time stop for stale positions, flow-reversal exit.
  * Capital guardrails: at most 5 open positions, bounded total exposure,
    a loss kill-switch that stops new probes, and paced small probes so the
    20-coin round-trip minimum is met without forcing bad trades late.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000

# --- sizing / risk -----------------------------------------------------------
PROBE_LAMPORTS = 30_000_000          # 0.03 SOL first bite (cap is 1% of reserve)
ADD1_LAMPORTS = 50_000_000           # house-money add after banking profit
ADD2_LAMPORTS = 80_000_000           # second house-money add
MAX_COIN_LAMPORTS = 200_000_000      # per-coin cost ceiling
MAX_EXPOSURE_LAMPORTS = 900_000_000
KILL_SWITCH_LAMPORTS = -450_000_000  # stop new probes beyond -0.45 SOL marked
MIN_ORDER_LAMPORTS = 12_000_000       # above the 0.01 SOL round-trip floor
BUY_SLIPPAGE_BPS = 3000
SELL_SLIPPAGE_BPS = 6000

# --- signal ------------------------------------------------------------------
FLOW_WINDOW_SLOTS = 100              # ~40 seconds of chain time
MIN_NET_INFLOW = 600_000_000         # 0.6 SOL net buys inside the window
MIN_BUYERS = 6
MIN_BUY_SELL_RATIO = 1.8
MIN_PRICE_RISE = 0.12                # window price gain at least +12%
MAX_PRICE_RISE = 1.60                # ...but not already vertical
MIN_REAL_RESERVE = 1_200_000_000
MAX_REAL_RESERVE = 6 * LAMPORTS
MAX_SINGLE_BUYER_SHARE = 0.45

# --- exits -------------------------------------------------------------------
STOP_LOSS = -0.15
TAKE_PROFIT = 0.40
TAKE_PROFIT_FRACTION = 0.50
TRAIL_ARM = 0.35                     # trailing stop arms at +35%
TRAIL_GIVEBACK = 0.25                # exit 25% below peak once armed
TIME_STOP_SLOTS = 500                # ~3 min without progress -> free the slot
ADD1_GAIN = 0.40
ADD2_GAIN = 1.00

# --- guardrail pacing ---------------------------------------------------------
WINDOW_SLOTS_EST = 54_000            # 6h at ~0.4s/slot
GUARDRAIL_COINS = 22                 # a little above the 20-coin minimum


class Coin:
    __slots__ = ("mint", "creator", "first_slot", "price", "real_reserve",
                 "complete", "flow", "buy_vol", "sell_vol", "trades",
                 "creator_sold", "last_trade_slot")

    def __init__(self, mint, slot):
        self.mint = mint
        self.creator = None
        self.first_slot = slot
        self.price = 0.0            # lamports per token unit, scaled by 1e6
        self.real_reserve = 0
        self.complete = False
        self.flow = deque()         # (slot, signed_lamports, user)
        self.buy_vol = 0
        self.sell_vol = 0
        self.trades = 0
        self.creator_sold = False
        self.last_trade_slot = slot


class Position:
    __slots__ = ("mint", "entry_slot", "peak_price", "adds", "banked")

    def __init__(self, mint, slot, price):
        self.mint = mint
        self.entry_slot = slot
        self.peak_price = price
        self.adds = 0
        self.banked = False


class Bot:
    def __init__(self):
        self.caps = {"max_open_positions": 5, "max_orders_per_batch": 16,
                     "max_order_bps_of_real_reserve": 100}
        self.capital = 10 * LAMPORTS
        self.tx_fee = 105_000
        self.coins = {}
        self.positions = {}         # mint -> Position (our intent)
        self.pending = {}           # client_id -> (side, mint)
        self.pending_buys = set()
        self.traded_mints = set()   # mints with a filled buy >= floor
        self.round_trips = set()
        self.realized = 0
        self.first_slot = None
        self.seq_counter = 0
        self.cash = self.capital
        self.holdings = {}          # mint -> (token_amount, cost_lamports)

    # -- harness messages -----------------------------------------------------
    def on_hello(self, msg):
        self.caps = msg.get("caps", self.caps)
        self.capital = int(msg.get("capital", {}).get("lamports", self.capital))
        self.cash = self.capital
        fees = msg.get("fees", {})
        self.tx_fee = (int(fees.get("base_fee_lamports", 5000))
                       + int(fees.get("priority_fee_lamports", 100000)))

    def _coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot)
            self.coins[mint] = c
        return c

    def _ingest(self, batch):
        slot = batch["slot"]
        for e in batch.get("events", []):
            kind = e.get("event")
            mint = e.get("mint")
            if not mint:
                continue
            c = self._coin(mint, e.get("slot", slot))
            if kind == "CreateEvent":
                c.creator = e.get("creator")
                vs = int(e.get("virtual_sol_reserves", 0))
                vt = int(e.get("virtual_token_reserves", 0))
                if vt > 0:
                    c.price = vs * 1e6 / vt
            elif kind == "CompleteEvent":
                c.complete = True
            elif kind == "TradeEvent":
                vs = int(e.get("virtual_sol_reserves", 0))
                vt = int(e.get("virtual_token_reserves", 0))
                if vt > 0:
                    c.price = vs * 1e6 / vt
                c.real_reserve = int(e.get("real_sol_reserves", 0))
                amount = int(e.get("sol_amount", 0))
                user = e.get("user", "")
                eslot = e.get("slot", slot)
                c.trades += 1
                c.last_trade_slot = eslot
                if e.get("is_buy"):
                    c.flow.append((eslot, amount, user))
                    c.buy_vol += amount
                else:
                    c.flow.append((eslot, -amount, user))
                    c.sell_vol += amount
                    if c.creator and user == c.creator:
                        c.creator_sold = True
        for m in batch.get("marks", []):
            c = self._coin(m["mint"], m.get("slot", slot))
            vq = int(m.get("virtual_quote_reserves", 0))
            vt = int(m.get("virtual_token_reserves", 0))
            if vt > 0 and vq > 0:
                c.price = vq * 1e6 / vt
            rq = int(m.get("real_quote_reserves", 0))
            if rq > 0:
                c.real_reserve = rq
        for f in batch.get("fills", []):
            self.pending.pop(f.get("client_id"), None)
            self.pending_buys.discard(f.get("mint"))
            if f.get("status") == "filled" and f.get("side") == "buy":
                if int(f.get("quote_lamports", 0)) >= 10_000_000:
                    self.traded_mints.add(f["mint"])
            if f.get("status") == "filled" and f.get("side") == "sell":
                if f["mint"] in self.traded_mints:
                    self.round_trips.add(f["mint"])
        account = batch.get("account") or {}
        if "cash_lamports" in account:
            self.cash = int(account["cash_lamports"])
            self.holdings = {
                p["mint"]: (int(p["token_amount"]), int(p["cost_lamports"]))
                for p in account.get("positions", [])
            }
            # Drop intent for positions the harness no longer holds and we
            # are not waiting on (completed / flattened / written off).
            for mint in list(self.positions):
                if mint not in self.holdings and mint not in self.pending_buys:
                    del self.positions[mint]

    def _prune_flow(self, c, slot):
        horizon = slot - FLOW_WINDOW_SLOTS
        flow = c.flow
        while flow and flow[0][0] < horizon:
            _, signed, _ = flow.popleft()
            if signed > 0:
                c.buy_vol -= signed
            else:
                c.sell_vol += signed

    def _flow_stats(self, c):
        buyers = {}
        for _, signed, user in c.flow:
            if signed > 0:
                buyers[user] = buyers.get(user, 0) + signed
        return buyers

    def _order_id(self):
        self.seq_counter += 1
        return "b%d" % self.seq_counter

    def _max_buy(self, c):
        bps = self.caps.get("max_order_bps_of_real_reserve", 100)
        return c.real_reserve * bps // 10_000

    def _marked_pnl(self):
        pnl = self.cash - self.capital
        for mint, (tokens, _cost) in self.holdings.items():
            c = self.coins.get(mint)
            if c and c.price > 0:
                pnl += int(tokens * c.price / 1e6 * 0.9875)
        return pnl

    def _exposure(self):
        return sum(cost for _t, cost in self.holdings.values())

    # -- decisions ------------------------------------------------------------
    def on_batch(self, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        self._ingest(batch)
        orders = []
        max_orders = self.caps.get("max_orders_per_batch", 16)
        max_pos = self.caps.get("max_open_positions", 5)

        # 1) exits and adds on open positions
        for mint in sorted(self.positions):
            if len(orders) >= max_orders:
                break
            pos = self.positions[mint]
            c = self.coins.get(mint)
            held = self.holdings.get(mint)
            if c is None or held is None or c.price <= 0:
                continue
            tokens, cost = held
            if tokens <= 0 or cost <= 0:
                continue
            value = tokens * c.price / 1e6 * 0.9875
            gain = value / cost - 1.0
            if c.price > pos.peak_price:
                pos.peak_price = c.price
            peak_gain = (tokens * pos.peak_price / 1e6 * 0.9875) / cost - 1.0
            self._prune_flow(c, slot)
            net_flow = c.buy_vol - c.sell_vol

            sell_all = None
            if c.complete:
                sell_all = "complete"
            elif gain <= STOP_LOSS:
                sell_all = "stop"
            elif peak_gain >= TRAIL_ARM and c.price <= pos.peak_price * (1 - TRAIL_GIVEBACK):
                sell_all = "trail"
            elif slot - pos.entry_slot >= TIME_STOP_SLOTS and gain < 0.05:
                sell_all = "stale"
            elif net_flow < -MIN_NET_INFLOW // 2 and gain < 0.10 and slot - pos.entry_slot > 100:
                sell_all = "reversal"
            if sell_all:
                orders.append({"side": "sell", "client_id": self._order_id(),
                               "mint": mint, "token_amount": str(tokens),
                               "max_slippage_bps": SELL_SLIPPAGE_BPS})
                continue
            if gain >= TAKE_PROFIT and not pos.banked:
                part = int(tokens * TAKE_PROFIT_FRACTION)
                if part > 0:
                    pos.banked = True
                    orders.append({"side": "sell", "client_id": self._order_id(),
                                   "mint": mint, "token_amount": str(part),
                                   "max_slippage_bps": SELL_SLIPPAGE_BPS})
                    continue
            # adds only with house money: profit already banked, flow pushing
            add = 0
            if pos.banked and pos.adds == 0 and gain >= ADD1_GAIN and net_flow > 0:
                add = ADD1_LAMPORTS
            elif pos.banked and pos.adds == 1 and gain >= ADD2_GAIN and net_flow > 0:
                add = ADD2_LAMPORTS
            if add and cost + add <= MAX_COIN_LAMPORTS and mint not in self.pending_buys:
                amount = min(add, self._max_buy(c), self.cash - self.tx_fee)
                if amount >= MIN_ORDER_LAMPORTS:
                    pos.adds += 1
                    self.pending_buys.add(mint)
                    orders.append({"side": "buy", "client_id": self._order_id(),
                                   "mint": mint, "quote_lamports": str(amount),
                                   "max_slippage_bps": BUY_SLIPPAGE_BPS})

        # 2) new probes
        open_count = len(set(self.holdings) | self.pending_buys)
        elapsed = slot - self.first_slot
        done_coins = len(self.round_trips | self.traded_mints)
        behind = done_coins < GUARDRAIL_COINS
        # Pace against the clock: relax early enough that the 20-coin
        # round-trip guardrail is never left to the last minutes.
        pace = GUARDRAIL_COINS * min(1.0, elapsed / (WINDOW_SLOTS_EST * 0.8))
        urgent = behind and done_coins < pace - 2
        killed = self._marked_pnl() <= KILL_SWITCH_LAMPORTS and not urgent
        if (open_count < max_pos and len(orders) < max_orders and not killed
                and self._exposure() < MAX_EXPOSURE_LAMPORTS):
            relax = 0.45 if urgent else 1.0
            scored = []
            for mint, c in self.coins.items():
                if mint in self.positions or mint in self.pending_buys:
                    continue
                if c.complete or c.creator_sold or c.price <= 0:
                    continue
                if slot - c.last_trade_slot > 60:
                    continue
                reserve_cap = 25 * LAMPORTS if urgent else MAX_REAL_RESERVE
                if not (MIN_REAL_RESERVE <= c.real_reserve <= reserve_cap):
                    continue
                self._prune_flow(c, slot)
                net = c.buy_vol - c.sell_vol
                if net < MIN_NET_INFLOW * relax:
                    continue
                if c.sell_vol > 0 and c.buy_vol < MIN_BUY_SELL_RATIO * relax * c.sell_vol:
                    continue
                buyers = self._flow_stats(c)
                if len(buyers) < max(4, int(MIN_BUYERS * relax)):
                    continue
                if buyers and max(buyers.values()) > MAX_SINGLE_BUYER_SHARE * c.buy_vol:
                    continue
                scored.append((net, mint))
            scored.sort(key=lambda t: (-t[0], t[1]))
            for _net, mint in scored:
                if open_count >= max_pos or len(orders) >= max_orders:
                    break
                c = self.coins[mint]
                stake = PROBE_LAMPORTS if not urgent else 30_000_000
                amount = min(stake, self._max_buy(c), self.cash - self.tx_fee,
                             MAX_EXPOSURE_LAMPORTS - self._exposure())
                if amount < MIN_ORDER_LAMPORTS:
                    continue
                self.positions[mint] = Position(mint, slot, c.price)
                self.pending_buys.add(mint)
                open_count += 1
                orders.append({"side": "buy", "client_id": self._order_id(),
                               "mint": mint, "quote_lamports": str(amount),
                               "max_slippage_bps": BUY_SLIPPAGE_BPS})
        return orders[:max_orders]


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            try:
                orders = bot.on_batch(msg)
            except Exception:
                orders = []
            out.write(json.dumps({"type": "reply", "seq": msg.get("seq", 0),
                                  "orders": orders}, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
