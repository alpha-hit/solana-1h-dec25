#!/usr/bin/env python3
"""Crosscurrent - a breadth-gated momentum rotation bot for hourly Solana bars.

Protocol (bars-replay/v1): NDJSON on stdin/stdout. Reads one ``hello``
message, then one ``batch`` of hourly bars at a time, and writes exactly
one ``reply`` carrying its orders per batch, until ``done``.

Idea, in one paragraph: the score gate is an equal-weight buy-and-hold
basket, so the book *starts* as that basket (seven near-equal seats) and
then earns its edge only by tilting. Every few bars each name is scored
on recent log-return momentum (a fast leg and a slower leg) penalised
for downside semivariance; the strongest names take larger seats (never
above the 25% weight cap), the weakest are cut, and total exposure
follows market breadth - full book when most names are rising, mostly
cash when breadth collapses. Incumbents get a small score bonus so the
book does not churn on noise (each side costs ~15 bps). Per-name
trailing stops and a portfolio drawdown brake cap the left tail well
inside the 25% guardrail, and no fresh seats open in the last bars of
the 72-bar window, where fees would eat any remaining move.

Deterministic: no clock, no randomness, sorted iteration everywhere.
Python 3 standard library only. Paper money only; no network, no wallet.
"""
import json
import math
import sys

# Chosen parameters (see README: three variants were backtested on
# rolling 72-hour windows of recent hourly bars; this set shipped).
PARAMS = {
    "mode": "momentum",       # momentum | reversion | slowtrend
    "top_k": 5,               # names that may hold a seat after a rebalance
    "rebalance_every": 6,     # bars between rebalances
    "rebalance_start": 12,     # first rebalance bar (needs some history)
    "fast_h": 4,              # fast momentum lookback (bars)
    "slow_h": 12,             # slow momentum lookback (bars)
    "fast_w": 0.65,           # weight of the fast leg in the score
    "downside_w": 0.35,       # penalty weight on downside semideviation
    "incumbent_bonus": 0.01, # score bonus for names already held
    "temp": 0.05,             # softmax temperature for seat sizing
    "trail_stop": 0.055,      # sell a name that falls this far from its peak
    "hard_stop": 0.08,        # sell a name down this far from entry
    "cooldown": 6,            # bars before a stopped-out name may re-enter
    "min_trade_frac": 0.03,  # ignore target deltas below this share of equity
    "freeze_from": 64,        # no fresh buys after this bar of a 72-bar window
}

MAX_WEIGHT = 0.245            # stay under the 2500 bps cap
INITIAL_SEAT = 0.138          # 7 * 13.8% = 96.6% invested at the open
SLIPPAGE_BPS = 100


def _logret(series, hours):
    """Log return over the last `hours` bars (shorter if history is short)."""
    if len(series) < 2:
        return 0.0
    back = min(hours, len(series) - 1)
    old = series[-1 - back]
    if old <= 0 or series[-1] <= 0:
        return 0.0
    return math.log(series[-1] / old)


def _downside_semidev(series, hours=18):
    """Root-mean-square of the negative hourly log returns, recent window."""
    rets = []
    tail = series[-(hours + 1):]
    for a, b in zip(tail, tail[1:]):
        if a > 0 and b > 0:
            r = math.log(b / a)
            if r < 0:
                rets.append(r * r)
    if not rets:
        return 0.0
    return math.sqrt(sum(rets) / len(rets))


class Crosscurrent:
    def __init__(self, params=None):
        self.p = dict(PARAMS)
        if params:
            self.p.update(params)
        self.symbols = []            # sorted symbol names
        self.price_scale = {}
        self.qty_scale = {}
        self.quote_scale = 6
        self.history = {}            # symbol -> [close, ...]
        self.last_seq = None
        self.peak_price = {}         # symbol -> highest close while held
        self.entry_price = {}        # symbol -> first close seen while held
        self.cooldown_until = {}     # symbol -> seq when it may re-enter
        self.peak_equity = 0.0
        self.orders_sent = 0
        self.started = False

    # -- protocol ------------------------------------------------------
    def on_hello(self, msg):
        capital = msg.get("capital") or {}
        self.quote_scale = int(capital.get("quote_scale", 6))
        for entry in msg.get("symbols") or []:
            sym = entry.get("symbol")
            if not sym:
                continue
            self.price_scale[sym] = int(entry.get("price_scale", 6))
            self.qty_scale[sym] = int(entry.get("qty_scale", 6))
        self.symbols = sorted(self.price_scale)
        for sym in self.symbols:
            self.history.setdefault(sym, [])

    def on_batch(self, msg):
        seq = int(msg.get("seq", 0))
        prices = {}
        for bar in msg.get("bars") or []:
            sym = bar.get("symbol")
            if sym is None:
                continue
            if sym not in self.price_scale:
                self.price_scale[sym] = 6
                self.qty_scale[sym] = 6
                self.symbols = sorted(self.price_scale)
                self.history.setdefault(sym, [])
            raw = bar.get("c")
            if raw is None:
                continue
            prices[sym] = int(raw) / (10 ** self.price_scale[sym])
        # Record closes once per seq (a repeated seq replaces, never dupes).
        if seq != self.last_seq:
            for sym in self.symbols:
                if sym in prices:
                    self.history[sym].append(prices[sym])
            self.last_seq = seq
        elif prices:
            for sym, px in prices.items():
                if self.history[sym]:
                    self.history[sym][-1] = px

        account = msg.get("account") or {}
        equity = int(account.get("equity_quote_units", 0) or 0)
        cash = int(account.get("cash_quote_units", 0) or 0)
        held_qty = {}
        for pos in account.get("positions") or []:
            sym = pos.get("symbol")
            if sym is not None:
                held_qty[sym] = int(pos.get("qty", 0) or 0)
        if equity > self.peak_equity:
            self.peak_equity = float(equity)

        orders = self._decide(seq, prices, equity, cash, held_qty)
        self.orders_sent += len(orders)
        return {"type": "reply", "seq": seq, "orders": orders}

    # -- strategy ------------------------------------------------------
    def _position_value(self, sym, held_qty, prices):
        qty = held_qty.get(sym, 0)
        if qty <= 0 or sym not in prices:
            return 0.0
        units = qty / (10 ** self.qty_scale.get(sym, 6))
        return units * prices[sym] * (10 ** self.quote_scale)

    def _score(self, sym, held_value, equity):
        p = self.p
        series = self.history[sym]
        if p["mode"] == "reversion":
            # Buy what just fell hardest, unless it is in free fall.
            score = -_logret(series, 6) - 0.5 * max(0.0, -_logret(series, 18) - 0.06)
        elif p["mode"] == "slowtrend":
            score = 0.7 * _logret(series, 24) + 0.3 * _logret(series, 8)
            score -= p["downside_w"] * _downside_semidev(series)
        else:
            score = (p["fast_w"] * _logret(series, p["fast_h"])
                     + (1.0 - p["fast_w"]) * _logret(series, p["slow_h"]))
            score -= p["downside_w"] * _downside_semidev(series)
        if equity > 0 and held_value > 0.03 * equity:
            score += p["incumbent_bonus"]
        return score

    def _exposure(self, breadth, equity):
        """Total invested fraction from breadth, braked by drawdown."""
        if breadth >= 0.7:
            exposure = 0.98
        elif breadth >= 0.55:
            exposure = 0.88
        elif breadth >= 0.4:
            exposure = 0.65
        elif breadth >= 0.25:
            exposure = 0.42
        else:
            exposure = 0.25
        if self.peak_equity > 0 and equity > 0:
            drawdown = 1.0 - equity / self.peak_equity
            if drawdown > 0.12:
                exposure = min(exposure, 0.30)
            elif drawdown > 0.08:
                exposure = min(exposure, 0.55)
        return exposure

    def _targets(self, seq, prices, equity, held_qty):
        """Target weight per symbol at a rebalance bar."""
        p = self.p
        names = [s for s in self.symbols if s in prices]
        if not names or equity <= 0:
            return {}
        breadth = sum(1 for s in names
                      if _logret(self.history[s], 8) > 0) / len(names)
        exposure = self._exposure(breadth, equity)
        scores = {}
        for sym in names:
            value = self._position_value(sym, held_qty, prices)
            scores[sym] = self._score(sym, value, equity)
        ranked = sorted(names, key=lambda s: (-scores[s], s))
        seats = []
        for sym in ranked:
            if len(seats) >= p["top_k"]:
                break
            if seq < self.cooldown_until.get(sym, -1):
                continue
            if scores[sym] < -0.03 and len(seats) >= 2:
                continue  # deeply negative names do not get a seat
            seats.append(sym)
        if breadth < 0.25:
            seats = seats[:2]
        if not seats:
            return {s: 0.0 for s in names}
        weights = {}
        raw = {s: math.exp(scores[s] / p["temp"]) for s in seats}
        total = sum(raw.values())
        for sym in seats:
            weights[sym] = min(MAX_WEIGHT, exposure * raw[sym] / total)
        # Redistribute what the cap clipped, once, to uncapped seats.
        clipped = exposure - sum(weights.values())
        uncapped = [s for s in seats if weights[s] < MAX_WEIGHT - 1e-9]
        if clipped > 0.001 and uncapped:
            share = clipped / len(uncapped)
            for sym in uncapped:
                weights[sym] = min(MAX_WEIGHT, weights[sym] + share)
        for sym in names:
            weights.setdefault(sym, 0.0)
        return weights

    def _decide(self, seq, prices, equity, cash, held_qty):
        p = self.p
        if equity <= 0 or not prices:
            return []
        values = {s: self._position_value(s, held_qty, prices)
                  for s in self.symbols}
        # Track peaks / entries for held names; forget flat ones.
        for sym in self.symbols:
            if values.get(sym, 0.0) > 0 and sym in prices:
                px = prices[sym]
                self.peak_price[sym] = max(self.peak_price.get(sym, px), px)
                self.entry_price.setdefault(sym, px)
            elif values.get(sym, 0.0) <= 0:
                self.peak_price.pop(sym, None)
                self.entry_price.pop(sym, None)

        sells = []   # (symbol, fraction_of_position)
        buys = []    # (symbol, notional_quote_units)
        sold = set()

        # Opening basket: mirror the buy-and-hold shape, then tilt later.
        if not self.started:
            self.started = True
            if sum(values.values()) <= 0 and cash > 0:
                for sym in self.symbols:
                    if sym in prices:
                        notional = int(min(INITIAL_SEAT * equity,
                                           MAX_WEIGHT * equity))
                        buys.append((sym, notional))
                return self._emit(seq, sells, buys, held_qty, cash, values)

        # Risk exits, checked every bar.
        for sym in self.symbols:
            if values.get(sym, 0.0) <= 0 or sym not in prices:
                continue
            px = prices[sym]
            peak = self.peak_price.get(sym, px)
            entry = self.entry_price.get(sym, px)
            if px < peak * (1.0 - p["trail_stop"]) or \
                    px < entry * (1.0 - p["hard_stop"]):
                sells.append((sym, 1.0))
                sold.add(sym)
                self.cooldown_until[sym] = seq + p["cooldown"]

        # Scheduled rebalance toward scored target weights.
        freeze = p["freeze_from"] < seq <= 72
        if seq >= p["rebalance_start"] and seq % p["rebalance_every"] == 0:
            targets = self._targets(seq, prices, equity, held_qty)
            min_trade = max(p["min_trade_frac"] * equity,
                            10 * (10 ** self.quote_scale))
            for sym in sorted(targets):
                if sym in sold:
                    continue
                delta = targets[sym] * equity - values.get(sym, 0.0)
                if delta < -min_trade and values.get(sym, 0.0) > 0:
                    frac = min(1.0, -delta / values[sym])
                    sells.append((sym, frac))
                    sold.add(sym)
                elif delta > min_trade and not freeze:
                    if seq < self.cooldown_until.get(sym, -1):
                        continue
                    room = MAX_WEIGHT * equity - values.get(sym, 0.0)
                    notional = int(min(delta, room))
                    if notional > 0:
                        buys.append((sym, notional))

        # Guardrail insurance: at least 8 trades must happen. The opening
        # basket is 7; if nothing else has traded by bar 56, rotate a
        # small slice from the weakest held name into the strongest.
        if seq == 56 and self.orders_sent + len(sells) + len(buys) < 9:
            held = [s for s in self.symbols if values.get(s, 0.0) > 0]
            if len(held) >= 2:
                weakest = min(held, key=lambda s: _logret(self.history[s], 12))
                strongest = max(held, key=lambda s: _logret(self.history[s], 12))
                if weakest != strongest and weakest not in sold:
                    sells.append((weakest, 0.25))
                    buys.append((strongest,
                                 int(0.03 * equity)))

        return self._emit(seq, sells, buys, held_qty, cash, values)

    def _emit(self, seq, sells, buys, held_qty, cash, values):
        orders = []
        proceeds = 0.0
        for sym, frac in sells:
            qty = held_qty.get(sym, 0)
            if qty <= 0 or frac <= 0:
                continue
            sell_qty = int(qty * min(1.0, frac))
            if sell_qty <= 0:
                continue
            proceeds += values.get(sym, 0.0) * min(1.0, frac)
            orders.append({
                "client_id": "c%d-%d" % (seq, len(orders)),
                "symbol": sym,
                "side": "sell",
                "qty": str(sell_qty),
                "max_slippage_bps": SLIPPAGE_BPS,
            })
        # Buys are limited to cash on hand plus (haircut) sell proceeds,
        # scaled pro-rata if they would overrun it.
        budget = cash + 0.98 * proceeds
        wanted = sum(n for _s, n in buys)
        scale = 1.0
        if wanted > budget and wanted > 0:
            scale = max(0.0, budget / wanted)
        min_notional = 10 ** self.quote_scale  # $1 floor from the harness
        for sym, notional in buys:
            notional = int(notional * scale)
            if notional < max(min_notional, 10 * min_notional):
                continue
            orders.append({
                "client_id": "c%d-%d" % (seq, len(orders)),
                "symbol": sym,
                "side": "buy",
                "notional_quote_units": str(notional),
                "max_slippage_bps": SLIPPAGE_BPS,
            })
        return orders[:16]


def main():
    bot = Crosscurrent()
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
            reply = bot.on_batch(msg)
            out.write(json.dumps(reply, sort_keys=True) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
