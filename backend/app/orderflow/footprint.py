"""Footprint (orderflow) candles built from trade ticks + best bid/ask.

Per price level we store [sell_volume, buy_volume] where side is the AGGRESSOR:
buy  = trade lifted the ask, sell = trade hit the bid.
"""
from __future__ import annotations
import math
from dataclasses import dataclass, field


@dataclass
class FootprintBar:
    start: int
    tick: float
    open: float
    high: float
    low: float
    close: float
    levels: dict = field(default_factory=dict)  # price -> [sell, buy]
    delta: float = 0.0
    volume: float = 0.0
    max_delta: float = 0.0  # running-delta extremes inside the bar
    min_delta: float = 0.0
    cvd: float = 0.0        # session cumulative delta at bar close

    def key(self, price: float) -> float:
        """Lower edge of the row holding price (tick = row size): 10-pt rows put 25929.9 in 25920."""
        return round(math.floor(price / self.tick + 1e-6) * self.tick, 4)

    def add(self, price: float, qty: float, side: int):
        """side: +1 buyer aggressor, -1 seller aggressor."""
        k = self.key(price)
        lv = self.levels.setdefault(k, [0.0, 0.0])
        lv[1 if side > 0 else 0] += qty
        self.volume += qty
        self.delta += side * qty
        self.max_delta, self.min_delta = max(self.max_delta, self.delta), min(self.min_delta, self.delta)
        self.high, self.low, self.close = max(self.high, price), min(self.low, price), price

    @property
    def poc(self) -> float | None:
        return max(self.levels, key=lambda p: sum(self.levels[p])) if self.levels else None

    def imbalances(self, ratio: float = 3.0, min_vol: float = 0.0):
        """Diagonal imbalances: ask@p vs bid@(p-tick) => buy; bid@p vs ask@(p+tick) => sell."""
        buys, sells = [], []
        for p, (sv, bv) in self.levels.items():
            below = self.levels.get(self.key(p - self.tick))
            above = self.levels.get(self.key(p + self.tick))
            if below is not None and bv >= min_vol and bv >= ratio * max(below[0], 1e-9):
                buys.append(p)
            if above is not None and sv >= min_vol and sv >= ratio * max(above[1], 1e-9):
                sells.append(p)
        return sorted(buys), sorted(sells)

    def stacked(self, prices: list, n: int) -> bool:
        """True if >= n imbalances on consecutive price levels."""
        run, best = 1, 1 if prices else 0
        for a, b in zip(prices, prices[1:]):
            run = run + 1 if abs(b - a - self.tick) < self.tick / 2 else 1
            best = max(best, run)
        return best >= n

    def to_dict(self, ratio: float = 3.0, min_vol: float = 0.0) -> dict:
        b, s = self.imbalances(ratio, min_vol)
        return {
            "t": self.start, "o": self.open, "h": self.high, "l": self.low, "c": self.close,
            "delta": self.delta, "volume": self.volume, "cvd": self.cvd, "poc": self.poc,
            "levels": {str(p): v for p, v in sorted(self.levels.items())},
            "buy_imb": b, "sell_imb": s,
        }


class FootprintBuilder:
    def __init__(self, timeframe_sec: int = 300, tick: float = 0.05):
        self.tf, self.tick = timeframe_sec, tick
        self.bar: FootprintBar | None = None
        self.last_price: float | None = None
        self.last_side = 1
        self.cvd = 0.0
        self._day = None

    def classify(self, price: float, bid: float | None, ask: float | None) -> int:
        if bid and ask:  # quote rule
            if price >= ask:
                return 1
            if price <= bid:
                return -1
        if self.last_price is not None:  # tick rule fallback
            if price > self.last_price:
                return 1
            if price < self.last_price:
                return -1
        return self.last_side

    def on_trade(self, ts: float, price: float, qty: float, bid=None, ask=None) -> FootprintBar | None:
        """Feed one trade. Returns the bar that just closed, if any."""
        side = self.classify(price, bid, ask)
        self.last_price, self.last_side = price, side
        day = int((ts + 19800) // 86400)  # IST session day
        if day != self._day:
            self._day, self.cvd = day, 0.0
        start = int(ts - ts % self.tf)
        closed = None
        if self.bar and start > self.bar.start:
            closed = self.bar
            self.bar = None
        if self.bar is None:
            self.bar = FootprintBar(start, self.tick, price, price, price, price)
        self.bar.add(price, qty, side)
        self.cvd += side * qty
        self.bar.cvd = self.cvd
        return closed
