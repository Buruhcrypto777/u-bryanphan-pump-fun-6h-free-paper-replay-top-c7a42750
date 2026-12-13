"""Bundle-launch rider for the pump.fun replay (agent-fun/replay/v2).

What the dev data taught this bot: chasing ordinary momentum flow loses --
by the time a crowd is visibly buying, the bonding curve has already priced
it in, and round-trip fees (~2.5% plus tx) eat what is left. The one launch
pattern that kept a positive expectancy was the *bundled launch*: a coin
whose real reserves jump to a large level (roughly 18-32 SOL) inside its
first slot or two, bought by at least five distinct wallets with no single
wallet dominating and essentially no sells yet. Those launches are usually
coordinated, and the coordination tends to keep pushing after we can get in.
Bundles that already overshoot past ~32 SOL in the birth slot are skipped:
in the dev replay those were the ones that dumped on late buyers. Smaller
bundles are roughly break-even at best, so they are only taken at probe
size, and only when the guardrail pace needs coins: if the count of distinct
round-tripped coins falls behind the pace needed for the 20-coin minimum,
the bot takes minimum-size confirmed-bundle or dip-recovery trades until it
is back on pace.

Exits are tiered. Big-bundle positions get room (wide stop, trailing stop
armed at +30%) because their winners run far; small positions are cut fast.
Pure standard library, fully deterministic: no clock, no randomness.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000

# --- entry tiers ----------------------------------------------------------
TIER_A_REAL = 18 * LAMPORTS        # big broad bundle: full stake
TIER_A2_REAL = 14 * LAMPORTS       # smaller bundle: guardrail probe only
BUNDLE_MIN_BUYERS = 5              # a coordinated launch has many wallets
BUNDLE_MAX_TOP_SHARE = 0.50        # ... and no single wallet dominating
WATCH_REAL = 12 * LAMPORTS         # mid bundle: watch, confirm, then decide
BUNDLE_MAX_AGE = 1                 # slots after creation the bundle must land in
BUNDLE_MIN_SHARE = 0.98            # cumulative buy share at decision time
BUNDLE_MAX_SELLS = 1
WATCH_MIN_SHARE = 0.999            # watchlist trigger wants a clean launch
CONFIRM_DELAY = 40                 # slots to wait before confirming a watch
CONFIRM_HOLD = 1.08                # price must hold 8% above the trigger price
WATCH_EXPIRY = 70                  # forget a watch after this many slots

STAKE_A = 50_000_000               # 0.05 SOL
STAKE_A2 = 12_000_000              # 0.012 SOL, guardrail minimum territory
STAKE_B = 15_000_000               # 0.015 SOL
STAKE_PROBE = 12_000_000           # 0.012 SOL, just over the guardrail minimum
MIN_STAKE = 12_000_000
CAP_FRACTION = 0.85                # stay under the 1%-of-real-reserve order cap

# --- exits per tier: (stop, trail_arm, trail_giveback, hard_take,
#                     stale_slots, stale_ratio, max_hold_slots) ------------
EXITS = {
    "A":     (0.75, 1.30, 0.82, 3.0, 3000, 1.00, 20000),
    "A2":    (0.90, 1.10, 0.93, 2.0, 1200, 1.02, 6000),
    "B":     (0.85, 1.25, 0.85, 2.5, 2500, 1.02, 12000),
    "probe": (0.90, 1.10, 0.93, 2.0, 1200, 1.02, 6000),
}
BUY_SLIPPAGE_BPS = {"A": 400, "A2": 800, "B": 800, "probe": 800}
SELL_SLIPPAGE_BPS = 1500

# --- guardrail pacing -------------------------------------------------------
# The final window is 6 hours, roughly 100k slots of slot-number span. Aim
# for ~24 distinct round trips by slot 90k so the 20-coin minimum is safe.
PACE_TARGET_COINS = 24
PACE_HORIZON_SLOTS = 90_000
PACE_SLACK = 2.0
WINDOW = 250                       # rolling flow window for probes


class Coin:
    """Per-mint state: curve reserves, cumulative launch flow, rolling flow."""

    __slots__ = (
        "mint", "created_slot", "complete", "real_quote", "virt_quote",
        "virt_token", "last_price", "peak_price", "cum_buy", "cum_sell",
        "n_sell", "trades", "win_buy", "win_sell", "early_buyers",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.created_slot = slot
        self.complete = False
        self.real_quote = 0
        self.virt_quote = 0
        self.virt_token = 0
        self.last_price = 0.0
        self.peak_price = 0.0
        self.cum_buy = 0
        self.cum_sell = 0
        self.n_sell = 0
        self.trades = deque()      # (slot, sol, is_buy) inside WINDOW
        self.win_buy = 0
        self.win_sell = 0
        self.early_buyers = {}     # user -> sol bought in the first slots

    def price(self):
        if self.virt_token > 0 and self.virt_quote > 0:
            return self.virt_quote / self.virt_token
        return self.last_price

    def cum_share(self):
        total = self.cum_buy + self.cum_sell
        return self.cum_buy / total if total > 0 else 0.0

    def bundle_breadth(self):
        """(distinct early buyers, largest early buyer's share of early buys)."""
        if not self.early_buyers:
            return 0, 1.0
        total = sum(self.early_buyers.values())
        top = max(self.early_buyers.values())
        return len(self.early_buyers), (top / total if total > 0 else 1.0)

    def note_trade(self, slot, sol, is_buy, user):
        p = self.price()
        if p > 0:
            self.last_price = p
            if p > self.peak_price:
                self.peak_price = p
        if is_buy:
            self.cum_buy += sol
            self.win_buy += sol
            if slot - self.created_slot <= BUNDLE_MAX_AGE:
                self.early_buyers[user] = self.early_buyers.get(user, 0) + sol
        else:
            self.cum_sell += sol
            self.n_sell += 1
            self.win_sell += sol
        self.trades.append((slot, sol, is_buy))
        cutoff = slot - WINDOW
        while self.trades and self.trades[0][0] < cutoff:
            _, s0, b0 = self.trades.popleft()
            if b0:
                self.win_buy -= s0
            else:
                self.win_sell -= s0

    def short_share(self, slot, span=100):
        buy = sell = 0
        for s, sol, is_buy in reversed(self.trades):
            if s < slot - span:
                break
            if is_buy:
                buy += sol
            else:
                sell += sol
        total = buy + sell
        return (buy / total if total > 0 else 0.0), buy


class Bot:
    def __init__(self, hello):
        self.caps = hello["caps"]
        fees = hello["fees"]
        self.tx_fee = int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])
        self.cash = int(hello["capital"]["lamports"])
        self.coins = {}
        self.positions = {}        # mint -> (tokens, cost)
        self.pending = {}          # client_id -> order dict (with tier)
        self.meta = {}             # mint -> {"tier", "entry_slot", "peak"}
        self.watch = {}            # mint -> (trigger_slot, trigger_price)
        self.traded = set()
        self.closed = set()
        self.first_slot = None
        self.counter = 0

    def coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot)
            self.coins[mint] = c
        return c

    def committed(self):
        mints = set(self.positions)
        for o in self.pending.values():
            if o["side"] == "buy":
                mints.add(o["mint"])
        return mints

    def free_cash(self):
        free = self.cash
        for o in self.pending.values():
            free -= self.tx_fee
            if o["side"] == "buy":
                free -= o["quote_lamports"]
        return free

    def order_cap(self, coin):
        return coin.real_quote * self.caps["max_order_bps_of_real_reserve"] // 10_000

    def next_id(self):
        self.counter += 1
        return "o%d" % self.counter

    # -- stream intake ------------------------------------------------------
    def absorb(self, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        for f in batch["fills"]:
            order = self.pending.pop(f["client_id"], None)
            if f["status"] != "filled":
                continue
            mint = f["mint"]
            if f["side"] == "buy":
                tier = order["tier"] if order else "B"
                self.meta[mint] = {"tier": tier, "entry_slot": f["slot"], "peak": 1.0}
            elif mint in self.traded:
                self.closed.add(mint)
        account = batch["account"]
        self.cash = int(account["cash_lamports"])
        self.positions = {
            p["mint"]: (int(p["token_amount"]), int(p["cost_lamports"]))
            for p in account["positions"]
            if int(p["token_amount"]) > 0
        }
        for m in batch["marks"]:
            c = self.coin(m["mint"], m["slot"])
            c.virt_token = int(m["virtual_token_reserves"])
            c.virt_quote = int(m["virtual_quote_reserves"])
            c.real_quote = int(m["real_quote_reserves"])
            p = c.price()
            if p > 0:
                c.last_price = p
                c.peak_price = max(c.peak_price, p)
        touched = []
        for e in batch["events"]:
            kind = e["event"]
            mint = e["mint"]
            if kind == "CreateEvent":
                c = self.coin(mint, e["slot"])
                c.created_slot = e["slot"]
                c.virt_token = int(e["virtual_token_reserves"])
                c.virt_quote = int(e["virtual_quote_reserves"])
                c.real_quote = 0
                p = c.price()
                if p > 0 and c.last_price == 0.0:
                    c.last_price = p
                    c.peak_price = p
            elif kind == "TradeEvent":
                c = self.coin(mint, e["slot"])
                c.virt_token = int(e["virtual_token_reserves"])
                c.virt_quote = int(e["virtual_quote_reserves"])
                c.real_quote = int(e["real_quote_reserves"])
                c.note_trade(e["slot"], int(e["sol_amount"]), bool(e["is_buy"]), e["user"])
                # Record the watchlist trigger at the moment the launch
                # first reaches mid-bundle size, still in its birth slot.
                if (mint not in self.watch and mint not in self.traded
                        and e["slot"] - c.created_slot <= 0
                        and c.real_quote >= WATCH_REAL
                        and c.cum_share() >= WATCH_MIN_SHARE):
                    self.watch[mint] = (e["slot"], c.last_price)
                touched.append(mint)
            else:  # CompleteEvent
                self.coin(mint, e["slot"]).complete = True
                self.watch.pop(mint, None)
        return touched

    # -- exits ---------------------------------------------------------------
    def exit_orders(self, slot):
        orders = []
        selling = {o["mint"] for o in self.pending.values() if o["side"] == "sell"}
        for mint, (tokens, cost) in self.positions.items():
            if mint in selling or cost <= 0:
                continue
            c = self.coins.get(mint)
            if c is None or c.complete:
                continue
            price = c.price()
            if price <= 0:
                continue
            meta = self.meta.setdefault(
                mint, {"tier": "B", "entry_slot": slot, "peak": 1.0})
            ratio = price * tokens / cost
            meta["peak"] = max(meta["peak"], ratio)
            stop, arm, giveback, hard, stale, stale_ratio, max_hold = EXITS[meta["tier"]]
            held = slot - meta["entry_slot"]
            if (ratio <= stop or ratio >= hard
                    or (meta["peak"] >= arm and ratio <= meta["peak"] * giveback)
                    or (held >= stale and ratio < stale_ratio)
                    or held >= max_hold):
                orders.append({
                    "side": "sell",
                    "client_id": self.next_id(),
                    "mint": mint,
                    "token_amount": str(tokens),
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                    "tier": meta["tier"],
                })
        return orders

    # -- entries ---------------------------------------------------------------
    def behind_pace(self, slot):
        if self.first_slot is None:
            return False
        elapsed = slot - self.first_slot
        if elapsed < 3_000:
            return False
        expected = PACE_TARGET_COINS * min(elapsed, PACE_HORIZON_SLOTS) / PACE_HORIZON_SLOTS
        have = len(self.closed | self.committed())
        return have < expected - PACE_SLACK

    def buy_order(self, mint, tier, stake, free):
        c = self.coins[mint]
        amount = min(stake, int(self.order_cap(c) * CAP_FRACTION))
        if amount < MIN_STAKE or free < amount + self.tx_fee:
            return None
        return {
            "side": "buy",
            "client_id": self.next_id(),
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS[tier],
            "tier": tier,
        }

    def entry_orders(self, slot, touched, budget):
        if budget <= 0:
            return []
        slots_free = self.caps["max_open_positions"] - len(self.committed())
        if slots_free <= 0:
            return []
        free = self.free_cash()
        orders = []
        taken = set()

        def take(mint, tier, stake):
            nonlocal free, slots_free
            if len(orders) >= min(budget, slots_free) or mint in taken:
                return False
            order = self.buy_order(mint, tier, stake, free)
            if order is None:
                return False
            orders.append(order)
            taken.add(mint)
            self.traded.add(mint)
            self.watch.pop(mint, None)
            free -= order["quote_lamports"] + self.tx_fee
            return True

        # 1) Fresh bundles decided on this batch, biggest first. Only a big
        #    *broad* bundle earns the full stake; a smaller one is taken at
        #    probe size only when the guardrail pace needs it.
        fresh = []
        pace_probe = self.behind_pace(slot)
        for mint in dict.fromkeys(touched):
            if mint in self.traded:
                continue
            c = self.coins[mint]
            age = slot - c.created_slot
            if (c.complete or age > BUNDLE_MAX_AGE
                    or c.cum_share() < BUNDLE_MIN_SHARE
                    or c.n_sell > BUNDLE_MAX_SELLS):
                continue
            buyers, top_share = c.bundle_breadth()
            if (TIER_A_REAL <= c.real_quote <= 32 * LAMPORTS
                    and buyers >= BUNDLE_MIN_BUYERS
                    and top_share <= BUNDLE_MAX_TOP_SHARE):
                fresh.append((-c.real_quote, mint, "A"))
            elif pace_probe and c.real_quote >= TIER_A2_REAL and buyers >= BUNDLE_MIN_BUYERS:
                fresh.append((-c.real_quote, mint, "A2"))
        for _neg, mint, tier in sorted(fresh):
            take(mint, tier, STAKE_A if tier == "A" else STAKE_A2)

        # 2) Watchlist confirmations: mid bundles still holding up.
        for mint, (trig_slot, trig_price) in list(self.watch.items()):
            if slot - trig_slot > WATCH_EXPIRY or mint in self.traded:
                del self.watch[mint]
                continue
            if slot - trig_slot < CONFIRM_DELAY:
                continue
            c = self.coins.get(mint)
            if c is None or c.complete:
                del self.watch[mint]
                continue
            if trig_price > 0 and c.price() >= trig_price * CONFIRM_HOLD:
                # Confirmed mid bundles are only break-even at best, so they
                # are bought at probe size and only when pace needs coins.
                if self.behind_pace(slot):
                    take(mint, "B", STAKE_PROBE)
                self.watch.pop(mint, None)
            elif slot - trig_slot > CONFIRM_DELAY + 20:
                del self.watch[mint]

        # 3) Guardrail probes only when behind pace: dip-recovery, tiny.
        if self.behind_pace(slot):
            probes = []
            for mint in dict.fromkeys(touched):
                if mint in self.traded or mint in taken:
                    continue
                c = self.coins[mint]
                if c.complete or c.real_quote < 5 * LAMPORTS or c.peak_price <= 0:
                    continue
                if c.last_price > c.peak_price * 0.65:
                    continue
                share, short_buy = c.short_share(slot)
                if share >= 0.65 and short_buy >= 300_000_000:
                    probes.append((-short_buy, mint))
            for _neg, mint in sorted(probes)[:1]:
                take(mint, "probe", STAKE_PROBE)
            if not probes:
                # Fallback so the guardrail never starves: strongest recent
                # buy flow on a liquid coin, still probe size.
                flow = []
                for mint in dict.fromkeys(touched):
                    if mint in self.traded or mint in taken:
                        continue
                    c = self.coins[mint]
                    if c.complete or c.real_quote < 3 * LAMPORTS:
                        continue
                    share, short_buy = c.short_share(slot)
                    if share >= 0.70 and short_buy >= LAMPORTS:
                        flow.append((-short_buy, mint))
                for _neg, mint in sorted(flow)[:1]:
                    take(mint, "probe", STAKE_PROBE)

        return orders

    def on_batch(self, batch):
        touched = self.absorb(batch)
        slot = batch["slot"]
        orders = self.exit_orders(slot)
        budget = self.caps["max_orders_per_batch"] - len(orders)
        orders.extend(self.entry_orders(slot, touched, budget))
        wire = []
        for o in orders:
            self.pending[o["client_id"]] = o
            if o["side"] == "buy":
                wire.append({
                    "side": "buy",
                    "client_id": o["client_id"],
                    "mint": o["mint"],
                    "quote_lamports": str(o["quote_lamports"]),
                    "max_slippage_bps": o["max_slippage_bps"],
                })
            else:
                wire.append({
                    "side": "sell",
                    "client_id": o["client_id"],
                    "mint": o["mint"],
                    "token_amount": o["token_amount"],
                    "max_slippage_bps": o["max_slippage_bps"],
                })
        return wire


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
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot is not None else []
            out.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":"),
            ) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
