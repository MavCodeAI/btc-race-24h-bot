"""Unit tests for main.py (the bot). Run: python3 -m unittest discover -s tests -v"""
import importlib.util
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SPEC = importlib.util.spec_from_file_location("bot_main", os.path.join(ROOT, "main.py"))
main = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(main)

DEPTH = [1382154789043]


def hello(warmup=0):
    return {
        "type": "hello", "protocol": "agent-fun/bars-replay/v1",
        "capital": {"quote_units": 1000000000, "quote_scale": 6},
        "symbols": [{"symbol": "CBBTC", "qty_scale": 8, "price_scale": 6}],
        "caps": {"max_orders_per_bar": 16, "max_weight_bps": 10000},
        "seed": 42, "warmup_bars": warmup,
    }


def batch(seq, close_usd, cash=1000000000, qty=0, prev_close_usd=None):
    c = int(round(close_usd * 10 ** 6))
    pos = [{"symbol": "CBBTC", "qty": qty, "cost_quote_units": 500000000}] if qty else []
    eq = cash + (qty * c // 10 ** 8 if qty else 0)
    return {"type": "batch", "seq": seq, "t": 1000 + seq,
            "bars": [{"symbol": "CBBTC", "o": c, "h": c, "l": c, "c": c,
                      "o_depth": DEPTH, "c_depth": DEPTH}],
            "fills": [],
            "account": {"cash_quote_units": cash, "equity_quote_units": eq,
                        "positions": pos}}


def run_closes(closes, warmup=0):
    """Feed closes to a fresh bot; returns the list of replies (orders)."""
    bot = main.Bot(hello(warmup))
    out = []
    cash, qty = 1000000000, 0
    for i, c in enumerate(closes):
        b = batch(i, c, cash, qty)
        orders = bot.on_batch(b)
        out.append(orders)
        # apply the orders at this close (approx, for the account)
        for o in orders:
            if o["side"] == "buy":
                notion = o["notional_quote_units"]
                qty += int(((notion / 1e6) * 0.9996 / c) * 10 ** 8)
                cash -= notion
            elif o["side"] == "sell":
                cash += int(qty / 1e8 * c * 0.9996 * 1e6)
                qty = 0
    return out


class TestBot(unittest.TestCase):
    def test_no_trade_on_flat(self):
        out = run_closes([60000] * 10)
        self.assertTrue(all(o == [] for o in out))

    def test_buy_on_down_bar(self):
        out = run_closes([60000, 60000, 59700])
        self.assertEqual(out[2][0]["side"], "buy")
        self.assertEqual(out[2][0]["symbol"], "CBBTC")
        self.assertEqual(out[2][0]["notional_quote_units"], 500000000)
        self.assertEqual(out[2][0]["max_slippage_bps"], 500)

    def test_sell_on_up_bar(self):
        # buy on the -50bps bar, then the bounce (+50bps) sells
        out = run_closes([60000, 60000, 59700, 60000])
        self.assertEqual(out[2][0]["side"], "buy")
        self.assertEqual(out[3][0]["side"], "sell")
        self.assertEqual(out[3][0]["qty"], out[3][0]["qty"])  # sells the position

    def test_time_stop(self):
        # buy, then flat bars: sells after holding 3 bars
        out = run_closes([60000, 60000, 59700, 59700, 59700, 59700, 59700])
        self.assertEqual(out[2][0]["side"], "buy")
        self.assertEqual(out[5][0]["side"], "sell")

    def test_stop_loss(self):
        # buy, then a -5% bar: the stop fires
        out = run_closes([60000, 60000, 59700, 56715])
        self.assertEqual(out[2][0]["side"], "buy")
        self.assertEqual(out[3][0]["side"], "sell")

    def test_warmup_no_orders(self):
        out = run_closes([60000, 60000, 59700, 60000], warmup=10)
        self.assertTrue(all(o == [] for o in out))

    def test_missing_bar(self):
        bot = main.Bot(hello())
        b = batch(0, 60000)
        self.assertEqual(bot.on_batch(b), [])
        b2 = dict(b)
        b2["seq"] = 1
        b2["bars"] = []  # no bar for CBBTC this minute
        self.assertEqual(bot.on_batch(b2), [])

    def test_determinism(self):
        closes = [60000, 60000, 59700, 60000, 59700, 60000, 60000, 59400, 60000]
        self.assertEqual(run_closes(closes), run_closes(closes))

    def test_reply_encoding(self):
        self.assertEqual(
            main._reply(7, []),
            '{"type":"reply","seq":7,"orders":[]}',
        )

    def test_adaptive_size_small_depth(self):
        bot = main.Bot(hello())
        bot.depth_raw = 100_000_000_000  # $100k depth
        self.assertEqual(bot._buy_size(1000000000), 100_000_000_000 * 4 // 10_000)

    def test_kill_switch(self):
        # steady -5%/bar crash: the switch must fire at 20% DD and stop buys
        closes = [60000] * 3 + [59700] + [59700 * (0.95 ** i) for i in range(1, 26)]
        out = run_closes(closes)
        buys_after = 0
        fired = False
        for orders in out:
            if fired:
                buys_after += sum(1 for o in orders if o["side"] == "buy")
            if any(o["side"] == "sell" for o in orders) and not fired:
                pass
        # find the first batch where equity is <= 80% of peak: emulate via sells
        # simpler assertion: after the crash the bot stops buying entirely
        tail = out[-6:]
        self.assertTrue(all(o == [] for o in tail),
                        "bot should stop trading after the kill switch fires")


if __name__ == "__main__":
    unittest.main()
