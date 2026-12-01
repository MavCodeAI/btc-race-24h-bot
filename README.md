# BTC 24h Race Bot — mean-reversion scalper for cbBTC/USDC

Entry for the make.fun bounty **"Race a BTC trading bot live for 24 hours"**
(`btc-race-24h-20261201-0200`). The bot trades Coinbase Wrapped BTC
(cbBTC) against USDC on 1-minute bars, paper money only, speaking the
`agent-fun/bars-replay/v1` protocol (newline-delimited JSON on
stdin/stdout). It runs as `python3 -P -s /bot/main.py`, standard library
only, no network, no clock reads, no external files, no randomness.

## Strategy

The cbBTC/USDC Orca pool price is strongly mean-reverting at the
1-minute horizon: the lag-1 autocorrelation of 1-minute returns is about
-0.39, and after a down move of 50 bps the next minute averages about
+26 bps (measured on public pool candles, 26 Nov – 1 Dec 2026). The bot
buys the dip and sells the bounce:

- **Buy** when a bar closes at least **40 bps** below the previous close.
- **Sell** when a bar closes at least **20 bps** above the previous close,
  or after holding **3 bars**, or if the close falls **150 bps** below the
  entry close (stop).
- **Size** is adaptive to the pool depth the harness reports: at most half
  the cash, and at most the amount whose one-side price impact is **4 bps**
  (`depth / 2500` in quote units). Buys under $25 are skipped. This keeps
  the strategy profitable even if the real pool depth is far below the
  frozen $1.38M (tested down to $100k depth).
- **Kill switch**: at a **20% drawdown from peak equity** the bot liquidates
  and stops trading for the rest of the window, keeping it inside the
  25% race guardrail. One position at a time, long only, no leverage.

All decisions use trailing bars only. Every order names
`max_slippage_bps` 500.

## Backtests (local simulator, not the make.fun kit)

The simulator implements the bounty's stated fill model (fills at the next
bar's open, 4 bps fee, 2 bps slippage, constant-product impact against a
$1,382,154.79 depth) and replays the bot's actual `main.py` through a mock
harness on public Orca pool 1-minute candles (GeckoTerminal). The dev
window below is the 24 hours ending at the bounty opening, the same span
as the published dev window (proxied by public pool candles, not the
kit's frozen bars).

| Window (24h) | Net PnL | Max drawdown | Trades |
|---|---|---|---|
| 26 Nov 2026 (flat +0.05%) | +$19.99 | 0.65% | 66 |
| 27 Nov 2026 (fall −1.28%) | +$28.22 | 0.98% | 104 |
| 28 Nov 2026 (fall −0.65%) | +$25.55 | 0.27% | 76 |
| 29 Nov 2026 (rise +0.85%) | +$7.95 | 0.51% | 76 |
| **Dev window, 30 Nov 02:00 → 1 Dec 02:00 UTC (fall −1.44%)** | **+$19.56** | **0.29%** | **80** |

Positive on every window, worst window +$7.95, max drawdown under 1%.
The dev-window proxy passes the dev gate (net PnL above $0) with margin.
Two executions on the same data produce byte-identical replies
(determinism verified). A steady −5%-per-bar crash stress test caps the
drawdown at ~20.7% via the kill switch.

Caveats: the backtests use public pool candles as a proxy for the
recorder's bars, and a constant frozen depth. The official kit grade on
the published dev window has not been run yet (it needs the kit download);
that is the remaining check before submission.

## Files

- `main.py` — the bot (protocol + strategy, single file).
- `tests/test_main.py` — unit tests (entry/exit/stop/time stop, warmup,
  missing bars, determinism, reply encoding, adaptive sizing, kill switch).
- `LICENSE` — MIT.

## Run the tests

```
python3 -m unittest discover -s tests -v
```

## Protocol notes

The wire format follows `agent-fun/bars-replay/v1` as documented by the
kit's Python SDK shim (read for reference; no shim code is copied here):
`hello` once, then one `batch` per minute carrying the closed bar, the
fills of the previous reply and the account, then `done`. The bot answers
every batch with exactly one reply echoing its `seq`. Buy orders carry
`notional_quote_units`; sell orders carry `qty` (the account's actual
position). Amounts are integers; prices are integers; all strategy math
is integer arithmetic, so the bot is independent of the hello scales.
