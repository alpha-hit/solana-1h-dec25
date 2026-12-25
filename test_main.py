#!/usr/bin/env python3
"""Contract + behaviour tests for Crosscurrent on synthetic hourly bars.

Simulates the bars-replay/v1 harness: one hello, then 72 batch messages,
expecting exactly one reply per batch. Orders fill one bar later (the
harness latency) at that bar's close with a 0.15% cost per side
(10 bps fee + 5 bps slippage).
"""
import json
import math
import subprocess
import sys

SYMBOLS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
START_CASH = 10_000 * 10 ** 6
COST = 0.0015


def path(kind, idx, bars=72):
    base = 25.0 + 17 * idx
    out = []
    for t in range(bars):
        if kind == "uptrend":
            drift = 0.003 + 0.0011 * idx
            p = base * math.exp(drift * t) * (1 + 0.006 * math.sin(t / 4 + idx))
        elif kind == "rotation":
            drift = 0.0065 if idx % 3 else -0.0055
            p = base * math.exp(drift * t) * (1 + 0.004 * math.sin(t / 3 + idx))
        elif kind == "crash":
            p = base * math.exp(-0.018 * t) * (1 + 0.003 * math.sin(t / 2 + idx))
        elif kind == "chop":
            p = base * (1 + 0.024 * math.sin(t / 2.5 + idx * 1.7))
        else:  # flat
            p = base * (1 + 0.001 * math.sin(t / 6 + idx))
        out.append(p)
    return out


def run(kind):
    paths = {s: path(kind, i) for i, s in enumerate(SYMBOLS)}
    proc = subprocess.Popen([sys.executable, "main.py"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            text=True)
    cash, positions, replies, orders = float(START_CASH), {}, [], []
    pending = []

    def send(msg):
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()

    send({"type": "hello", "capital": {"quote_scale": 6},
          "symbols": [{"symbol": s, "price_scale": 6, "qty_scale": 6}
                      for s in SYMBOLS]})
    peak, max_dd = float(START_CASH), 0.0
    for seq in range(72):
        # Fill last bar's orders at this close (1-bar latency).
        for order in pending:
            price = paths[order["symbol"]][seq]
            if order["side"] == "buy":
                notional = min(int(order["notional_quote_units"]), cash)
                cash -= notional
                positions[order["symbol"]] = \
                    positions.get(order["symbol"], 0.0) \
                    + notional * (1 - COST) / (price * 10 ** 6)
            else:
                qty = min(int(order["qty"]) / 10 ** 6,
                          positions.get(order["symbol"], 0.0))
                cash += qty * price * 10 ** 6 * (1 - COST)
                positions[order["symbol"]] = \
                    positions.get(order["symbol"], 0.0) - qty
        pending = []
        equity = cash + sum(positions[s] * paths[s][seq] * 10 ** 6
                            for s in positions)
        peak = max(peak, equity)
        max_dd = max(max_dd, 1 - equity / peak)
        send({"type": "batch", "seq": seq,
              "bars": [{"symbol": s, "c": str(int(paths[s][seq] * 10 ** 6)),
                        "c_depth": [str(50_000_000 * 10 ** 6)]}
                       for s in SYMBOLS],
              "account": {"equity_quote_units": str(int(equity)),
                          "cash_quote_units": str(int(cash)),
                          "positions": [
                              {"symbol": s,
                               "qty": str(int(positions[s] * 10 ** 6)),
                               "cost_quote_units": "0"}
                              for s in sorted(positions)
                              if positions[s] > 0]}})
        line = proc.stdout.readline()
        assert line, "no reply for batch %d" % seq
        reply = json.loads(line)
        assert reply["type"] == "reply" and reply["seq"] == seq, reply
        assert len(reply["orders"]) <= 16, reply
        replies.append(reply)
        for order in reply["orders"]:
            orders.append((seq, order, equity))
        if seq < 71:
            pending = reply["orders"]
    send({"type": "done"})
    proc.stdin.close()
    assert proc.wait(timeout=10) == 0
    final = cash + sum(positions[s] * paths[s][-1] * 10 ** 6
                       for s in positions if positions[s] > 0)
    hold = sum(START_CASH / len(SYMBOLS) * (1 - COST)
               * paths[s][-1] / paths[s][0] for s in SYMBOLS)
    return replies, orders, final, hold, max_dd


def check_schema(orders):
    ids = set()
    for _seq, order, equity in orders:
        assert order["side"] in ("buy", "sell")
        assert order["symbol"] in SYMBOLS
        assert order["max_slippage_bps"] == 100
        assert order["client_id"] not in ids
        ids.add(order["client_id"])
        if order["side"] == "buy":
            notional = int(order["notional_quote_units"])
            assert 1_000_000 <= notional <= 0.25 * equity + 1, order
            assert "qty" not in order
        else:
            assert int(order["qty"]) > 0
            assert "notional_quote_units" not in order


def main():
    results = {}
    for kind in ("uptrend", "rotation", "crash", "chop", "flat"):
        replies, orders, final, hold, max_dd = run(kind)
        check_schema(orders)
        assert len(replies) == 72
        assert len(orders) >= 8, (kind, len(orders))  # min-trades guardrail
        assert max_dd <= 0.25, (kind, max_dd)         # drawdown guardrail
        results[kind] = (final, hold, len(orders), max_dd)
        print("%-9s final %10.0f  hold %10.0f  orders %3d  maxDD %.1f%%"
              % (kind, final / 1e6, hold / 1e6, len(orders), max_dd * 100))
    # Tilting must beat the equal-weight basket when names diverge.
    assert results["rotation"][0] > results["rotation"][1], results["rotation"]
    # Breadth gating must lose less than buy-and-hold in a crash.
    assert results["crash"][0] > results["crash"][1], results["crash"]
    # Determinism: same tape, byte-identical replies.
    first = run("rotation")[0]
    second = run("rotation")[0]
    assert first == second
    print("all tests passed")


if __name__ == "__main__":
    main()
