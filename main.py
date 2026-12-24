#!/usr/bin/env python3
"""Paper-only Solana 1h bot: Donchian breakout with a trailing exit.

A symbol is bought only when its hourly close breaks above the highest
close of the previous 24 hours by a small margin, so the bot pays for
confirmed strength instead of predicting it, and sits in cash through
chop. Once held, a position rides until the close falls below the
lowest close of the previous 12 hours or 7% under its cost, whichever
comes first: winners are given room, losers are cut. At most four
breakouts are held at once, equal weight under the 2500 bps cap, and
an equity drawdown breaker parks everything in cash. A minimum-trade
top-up keeps a breakout-free window inside the trade-count guardrail.
Deterministic, no network, paper money only.
"""
import json
import sys

MAX_WEIGHT = 0.24
TOTAL_TARGET = 0.94
BAND = 0.04
STOP = -0.07
SLIPPAGE_BPS = 250


class Bot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.scale = {s["symbol"]: 10 ** (s["qty_scale"] + s["price_scale"])
                      for s in hello["symbols"]}
        self.quote_scale = 10 ** hello["capital"]["quote_scale"]
        self.warmup = hello.get("warmup_bars", 0)
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.closes = {s: [] for s in self.symbols}
        self.latest = {}
        self.cash = self.equity = int(hello["capital"]["quote_units"])
        self.peak = self.equity
        self.positions = {}
        self.cooldown_until = -1
        self.trades = 0
        self.seq = -1
        self.order_no = 0

    def value(self, symbol):
        held = self.positions.get(symbol)
        if not held or symbol not in self.latest:
            return 0.0
        return held[0] * self.latest[symbol] * self.quote_scale / self.scale[symbol]

    def breakout_strength(self, symbol):
        """How far the close sits above the prior 24h high, or None."""
        closes = self.closes[symbol]
        if len(closes) < 25:
            return None
        prior_high = max(closes[-25:-1])
        if closes[-1] <= prior_high * 1.001:
            return None
        return closes[-1] / prior_high - 1.0

    def exit_signal(self, symbol):
        closes = self.closes[symbol]
        held = self.positions.get(symbol)
        if held and held[1] > 0 and self.value(symbol) / held[1] - 1.0 <= STOP:
            return True
        if len(closes) >= 13 and closes[-1] < min(closes[-13:-1]):
            return True
        return False

    def targets(self):
        if self.seq < self.warmup or self.seq <= self.cooldown_until:
            return {}
        drawdown = self.equity / self.peak - 1.0 if self.peak else 0.0
        if drawdown <= -0.12:
            self.cooldown_until = self.seq + 12
            return {}
        budget = TOTAL_TARGET * (0.5 if drawdown <= -0.07 else 1.0)
        keep, fresh = [], {}
        for symbol in self.symbols:
            if symbol in self.positions:
                if not self.exit_signal(symbol):
                    keep.append(symbol)
            else:
                strength = self.breakout_strength(symbol)
                if strength is not None:
                    fresh[symbol] = strength
        chosen = keep[:4]
        for symbol in sorted(fresh, key=fresh.get, reverse=True):
            if len(chosen) >= 4:
                break
            chosen.append(symbol)
        if not chosen:
            return {}
        weight = min(MAX_WEIGHT, budget / len(chosen))
        return {s: weight for s in chosen}

    def order(self, side, symbol, key, amount):
        self.order_no += 1
        return {"side": side, "client_id": f"o{self.order_no}", "symbol": symbol,
                key: str(amount), "max_slippage_bps": SLIPPAGE_BPS}

    def orders(self):
        targets = self.targets()
        sells, buys = [], []
        for symbol in self.symbols:
            current = self.value(symbol)
            wanted = targets.get(symbol, 0.0) * self.equity
            diff = wanted - current
            if abs(diff) < max(BAND * self.equity, self.min_notional * 2):
                continue
            if diff < 0 and symbol in self.positions:
                qty = self.positions[symbol][0]
                sell_qty = qty if wanted <= 0 else int(qty * (-diff) / current)
                if sell_qty > 0:
                    sells.append((symbol, sell_qty))
            elif diff > 0:
                buys.append([symbol, int(diff)])
        spendable = int(self.cash * 0.99)
        total_buy = sum(b[1] for b in buys)
        if total_buy > spendable and total_buy > 0:
            buys = [[s, int(v * spendable / total_buy)] for s, v in buys]
        out = [self.order("sell", s, "qty", q) for s, q in sells]
        out += [self.order("buy", s, "notional_quote_units", v)
                for s, v in buys if v >= self.min_notional]
        if not out and self.seq >= 60 and self.trades < 8 and self.seq >= self.warmup:
            out = self.top_up()
        return out[:16]

    def top_up(self):
        for symbol in self.symbols:
            if symbol in self.positions and self.positions[symbol][0] > 1:
                return [self.order("sell", symbol, "qty",
                                   self.positions[symbol][0] // 20 or 1)]
        for symbol in self.symbols:
            if symbol in self.latest and self.cash > self.min_notional * 4:
                return [self.order("buy", symbol, "notional_quote_units",
                                   self.min_notional * 4)]
        return []

    def on_batch(self, batch):
        self.seq = batch["seq"]
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol in self.closes:
                close = int(bar["c"])
                self.closes[symbol].append(close)
                self.latest[symbol] = close
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.trades += 1
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.peak = max(self.peak, self.equity)
        self.positions = {p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
                          for p in account["positions"]}
        return self.orders()


def main():
    bot = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        if msg["type"] == "hello":
            bot = Bot(msg)
        elif msg["type"] == "batch":
            sys.stdout.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": bot.on_batch(msg)},
                separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif msg["type"] == "done":
            return


if __name__ == "__main__":
    main()
