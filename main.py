"""Mean-reversion scalper for cbBTC/USDC on agent-fun/bars-replay/v1.

Strategy (chosen by backtesting on public Orca pool 1-minute candles):
  The cbBTC/USDC pool price is strongly mean-reverting at the 1-minute
  horizon (lag-1 autocorrelation of 1-minute returns about -0.39; after a
  down move of 50 bps the next minute averages about +26 bps). The bot
  buys the dip and sells the bounce:
    - BUY when a bar closes at least 40 bps below the previous close.
    - SELL when a bar closes at least 20 bps above the previous close,
      or after holding 3 bars, or if the close falls 150 bps below the
      entry close (stop).
  Size is adaptive to the pool depth the harness reports: at most half the
  cash, and at most the amount whose one-side price impact is 4 bps
  (depth / 2500 in quote units). Buys under $25 are skipped. One position
  at a time, long only, no leverage.

Protocol: newline-delimited JSON on stdin/stdout. The harness sends
``hello`` once, then one ``batch`` per minute, then ``done``. The bot
answers every batch with exactly one reply echoing its ``seq`` and exits
0 on ``done``. stdout carries protocol lines only.

All decisions use trailing bars only. No network, no wall clock, no files
outside the repository, no randomness: two executions on the same data
produce the same orders. Standard library only.
"""

import json
import sys

PROTOCOL = "agent-fun/bars-replay/v1"

# --- Strategy parameters (bps unless noted) ---
ENTER_BPS = 40          # buy when a bar closes >= 40 bps below the prev close
EXIT_BPS = 20           # sell when a bar closes >= 20 bps above the prev close
MAX_HOLD_BARS = 3       # sell after holding this many bars
STOP_BPS = 150          # sell if the close is >= 150 bps below the entry close
MAX_SLIPPAGE_BPS = 500  # generous cap; normal fills move only a few bps
MIN_NOTIONAL_QUOTE = 25_000_000   # $25 in quote units (micro-USDC)
FALLBACK_DEPTH_RAW = 1_382_154_789_043  # frozen shallow-side depth, USDC raw

# A buy may take the position to at most this share of cash, and its
# one-side price impact is capped at IMPACT_BPS_CAP bps of the depth.
CASH_SHARE_NUM = 1
CASH_SHARE_DEN = 2
IMPACT_BPS_CAP = 4


class Bot:
    """One run: protocol state plus the strategy's own state."""

    def __init__(self, hello):
        self.hello = hello
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        # One asset in this universe; take it from hello, do not hard-code.
        self.symbol = hello["symbols"][0]["symbol"]
        self.cash = int(hello["capital"]["quote_units"])
        self.seq = -1
        self.warmup_bars = int(hello.get("warmup_bars", 0))
        self._next_client = 1
        # Strategy state.
        self.prev_close = None    # previous bar's close (int price units)
        self.depth_raw = FALLBACK_DEPTH_RAW
        self.entry_close = None   # close at which the current buy was decided
        self.bars_held = 0        # batches since the buy decision
        self.peak_equity = None   # highest equity seen (quote units)
        self.stopped = False      # kill switch latched: stop trading

    def _check_kill_switch(self, batch):
        """Latch the kill switch at a 20% drawdown from peak equity: the
        race guardrail is 25%, so this keeps the entry inside it even if
        the mean reversion breaks down on the unseen window. Returns True
        if the switch just fired (caller must liquidate)."""
        account = batch.get("account") or {}
        equity = int(account.get("equity_quote_units", self.cash))
        if self.peak_equity is None or equity > self.peak_equity:
            self.peak_equity = equity
        if self.stopped:
            return False
        if equity * 10_000 <= self.peak_equity * 8_000:
            self.stopped = True
            return True
        return False

    @property
    def warming_up(self):
        return self.warmup_bars > 0 and self.seq < self.warmup_bars

    def _client_id(self):
        cid = "o%d" % self._next_client
        self._next_client += 1
        return cid

    def _bar(self, batch):
        for bar in batch.get("bars", []):
            if bar.get("symbol") == self.symbol:
                return bar
        return None

    def _position_qty(self, batch):
        account = batch.get("account") or {}
        for pos in account.get("positions", []):
            if pos.get("symbol") == self.symbol:
                return int(pos.get("qty", 0))
        return 0

    def _cash(self, batch):
        account = batch.get("account") or {}
        return int(account.get("cash_quote_units", self.cash))

    def _buy_size(self, cash):
        """Notional in quote units: at most half the cash, and at most the
        amount whose one-side price impact is IMPACT_BPS_CAP bps."""
        by_cash = cash * CASH_SHARE_NUM // CASH_SHARE_DEN
        by_depth = self.depth_raw * IMPACT_BPS_CAP // 10_000
        size = by_cash if by_cash < by_depth else by_depth
        return size

    def on_batch(self, batch):
        """Decide the orders for one batch; returns a list of wire orders."""
        self.seq = int(batch["seq"])
        cash = self._cash(batch)
        self.cash = cash
        qty = self._position_qty(batch)
        bar = self._bar(batch)

        close = None
        ret_bps = None
        if bar is not None:
            close = int(bar["c"])
            depth = bar.get("c_depth")
            if depth and int(depth[0]) > 0:
                self.depth_raw = int(depth[0])
            if self.prev_close is not None and self.prev_close > 0:
                ret_bps = (close - self.prev_close) * 10_000 // self.prev_close
            self.prev_close = close

        # Kill switch first: at 20% down from peak equity, liquidate and
        # stop trading for the rest of the window.
        if self._check_kill_switch(batch):
            self.entry_close = None
            self.bars_held = 0
            if qty > 0:
                return [self._sell_order(qty)]
            return []
        if self.stopped:
            # Latched: no new buys, but keep trying to liquidate while held.
            if qty > 0:
                return [self._sell_order(qty)]
            return []

        # A missing bar still gets a reply; only the time stop can fire.
        if self.entry_close is not None:
            self.bars_held += 1
            if qty == 0:
                # The buy never filled (rejected) or the position closed.
                self.entry_close = None
                self.bars_held = 0
            else:
                if self._should_sell(close, ret_bps):
                    self.entry_close = None
                    self.bars_held = 0
                    return [self._sell_order(qty)]
                return []
        elif qty > 0:
            # Holding a position we did not open (defensive; should not
            # happen in a fresh run). Adopt the latest close as the entry.
            self.entry_close = close
            self.bars_held = 0
            return []

        if self.warming_up:
            return []
        if bar is None or ret_bps is None:
            return []
        if ret_bps <= -ENTER_BPS:
            size = self._buy_size(cash)
            if size < MIN_NOTIONAL_QUOTE:
                return []
            if size < 1_000_000:  # below the $1 minimum notional
                return []
            self.entry_close = close
            self.bars_held = 0
            return [{
                "side": "buy",
                "client_id": self._client_id(),
                "symbol": self.symbol,
                "notional_quote_units": size,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            }]
        return []

    def _should_sell(self, close, ret_bps):
        if self.bars_held >= MAX_HOLD_BARS:
            return True
        if ret_bps is not None and ret_bps >= EXIT_BPS:
            return True
        if close is not None and self.entry_close:
            if (close - self.entry_close) * 10_000 // self.entry_close <= -STOP_BPS:
                return True
        return False

    def _sell_order(self, qty):
        return {
            "side": "sell",
            "client_id": self._client_id(),
            "symbol": self.symbol,
            "qty": qty,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }


def _reply(seq, orders):
    return json.dumps(
        {"type": "reply", "seq": seq, "orders": orders},
        separators=(",", ":"),
        ensure_ascii=False,
    )


def main():
    bot = None
    out = sys.stdout
    for raw in sys.stdin.buffer:
        line = raw.decode("utf-8").strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            if msg.get("protocol") != PROTOCOL:
                raise SystemExit("unexpected protocol: %r" % (msg.get("protocol"),))
            if bot is not None:
                raise SystemExit("second hello")
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                raise SystemExit("batch before hello")
            orders = bot.on_batch(msg)
            out.write(_reply(int(msg["seq"]), orders) + "\n")
            out.flush()
        elif kind == "done":
            if bot is None:
                raise SystemExit("done before hello")
            return 0
        else:
            raise SystemExit("unknown message type: %r" % (kind,))
    raise SystemExit("input ended before done")


if __name__ == "__main__":
    sys.exit(main())
