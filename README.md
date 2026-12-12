# u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3

![make.fun](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3.svg)
![rank](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/mbahjito087-stack/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/rank.svg)
![reward](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/mbahjito087-stack/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/reward.svg)

**Senja Momentum** — a selective Pump.fun paper-trading bot for the
[Pump.fun 6h Paper Sprint](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)
bounty. Leaderboard:
https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3

## Strategy

Cash is the default position: most fresh Pump.fun coins die, and a paid
place requires finishing above holding cash, so the bot is deliberately
picky with its 10 SOL paper portfolio.

- **No sniping.** The first trades of a coin are bots and the dev; the bot
  waits for at least 20 trades and 14 buys before a coin is even eligible.
- **Confirmed momentum only.** Entry requires price 2.5x–5x above its birth
  price, still rising versus ~10 trades ago, not vertical versus ~5 trades
  ago, within 15% of its peak, at least 74% of volume on the buy side,
  at least 8 SOL of buy volume, at least 10 distinct traders, and no single
  whale sell that dwarfs the flow.
- **Small, capped stakes.** 0.35 SOL per entry (0.5 SOL for the strongest
  setups), never more than the harness size cap (a slice of the curve's
  real quote reserves), at most 2.5 SOL deployed, one new buy per batch
  and a ~10-minute cooldown between entries — turnover is not free.
- **Mechanical exits.** Stop-loss at -25%, sell half at 1.8x, half of the
  remainder at 4x, a trailing stop (70% of peak) once a position is up
  1.8x, an immediate exit on a rug-style crash, and stall/dead-coin exits
  that free the slot. An exited coin is never re-bought, and a refused
  buy is never retried.
- **Deterministic.** No clock, no randomness, no network.

## Run

Python 3.13, standard library only. The bot speaks the
agent-fun/replay/v2 protocol: NDJSON over stdin/stdout. The harness
sends a `hello` (capital, caps, fees), then one `batch` per slot with
events, marks, fills and the account, and finally `done`; the bot
answers every batch with one `reply` echoing the batch `seq`, holding
buy orders (`quote_lamports`) and sell orders (`token_amount`), each
with `max_slippage_bps`. The wire framing lives in the vendored SDK
shim at `vendor/makefun_bot.py`; `main.py` only decides the orders.

```sh
python3 -P -s main.py < stream.ndjson
```

Example reply:

```json
{"type": "reply", "seq": 1, "orders": [{"side": "buy", "client_id": "o1", "mint": "Abc...pump", "quote_lamports": "350000000", "max_slippage_bps": 3000}]}
```

## License

MIT — see [LICENSE](LICENSE).

Built for make.fun — join with ref=2behakk4 (https://make.fun/r/2behakk4).
