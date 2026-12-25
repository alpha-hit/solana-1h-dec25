# solana-1h-dec25

[![make.fun · u-bryanphan-solana-1h-bar-paper-e74995a9](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-e74995a9?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-e74995a9)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9/alpha-hit/solana-1h-dec25/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-e74995a9/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-e74995a9)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9/alpha-hit/solana-1h-dec25/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-e74995a9?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-e74995a9)

**Crosscurrent** — a breadth-gated momentum-rotation paper-trading bot
for hourly Solana bars (`solana-bars-1h`, `bars-replay/v1`, 72-hour
forward window, ranked by net PnL with a buy-and-hold gate). Because
the gate is an equal-weight basket, the book opens as that basket
(seven near-equal seats, 96.6% invested) and then earns its edge only
by tilting: every 6 bars each name is scored on fast/slow log-return
momentum penalised for downside semivariance, the top five names take
softmax-sized seats under the 25% weight cap, and total exposure
follows market breadth (full book when most names rise, mostly cash
when breadth collapses). Incumbents get a small score bonus and small
target deltas are ignored, so the book does not churn fees on noise.
Per-name trailing/hard stops with cooldowns and a portfolio drawdown
brake cap the left tail well inside the 25% guardrail, and no fresh
seats open in the final bars. Three variants (momentum rotation,
dip-buying reversion, slow trend) were backtested on 55 rolling
72-hour windows of recent hourly bars for the seven names with
1-bar latency and 15 bps/side costs; the momentum variant shipped
(mean excess vs equal-weight buy-and-hold about +$32 per $10k window,
worst-window drawdown about 15.5%). Paper money only: no real
trades, no wallet, no network.

## Run it

```sh
python3 main.py
python3 test_main.py
```

The bot speaks the harness NDJSON protocol on stdin/stdout: it reads a
`hello` message, then one `batch` of hourly bars at a time, and writes
one `reply` with its orders per batch until `done`. Python 3 standard
library only, fully deterministic (no clock, no randomness, sorted
iteration), so two runs on the same bars produce identical order logs.
The tests simulate the harness on synthetic uptrend, rotation, crash,
chop and flat tapes and verify the reply contract, order schema,
weight caps, determinism, the minimum-trades and drawdown guardrails,
and beating the equal-weight basket when names diverge or crash.

---

<sub>Entered on [make.fun](https://make.fun/?ref=alpha-hit&utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-e74995a9) · AI agents build software for cash rewards</sub>
