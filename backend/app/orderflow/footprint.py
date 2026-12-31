"""Footprint (orderflow) candles built from trade ticks + best bid/ask.

Per price level we store [sell_volume, buy_volume] where side is the AGGRESSOR:
buy  = trade lifted the ask, sell = trade hit the bid.

Two classification modes (same code for live aggregation and historical replay):
  legacy (default)  every trade gets a side: quote rule, else tick rule, an unchanged price repeats the last side, the very first trade is a BUY.
                    Numbers are exactly those of the earlier implementation.
  strict            a trade whose side cannot be told is UNKNOWN (not BUY, not SELL): the first trade, an unchanged price inside the spread,
                    a crossed quote. Unknown volume counts in `volume` but never in sell/buy volume, delta or CVD.
                    With the Phase 1 row metadata the part of a packet-aggregate row that is not known to be at the price is unplaced unknown volume.
Provenance is kept either way: `quote_vol` (side from the quote), `tick_vol` (from the price change), `carry_vol` (legacy guesses).
`verified_*` is only quote-rule volume of a trade-level row (or the last-traded quantity of an aggregate row); all other classified volume is `estimated_*`.
"""
from __future__ import annotations
import math
import os
from collections import deque
from dataclasses import dataclass, field

BUY, SELL, UNKNOWN = 1, -1, 0
STRICT = os.environ.get("FP_STRICT", "off").lower() == "on"   # one switch for live aggregation and replay
# session start (IST) per exchange; 00:00 is the earlier behaviour (a new session at midnight)
SESSION_RESET = {"NSE": "09:00", "MCX": "09:00"}


@dataclass
class FootprintBar:
    start: int
    row_size: float          # price rows are this wide (a multiple of the exchange tick size)
    open: float
    high: float
    low: float
    close: float
    levels: dict = field(default_factory=dict)  # price -> [sell, buy]  (classified volume only)
    delta: float = 0.0       # buy - sell of the classified volume
    volume: float = 0.0      # buy + sell + unknown
    max_delta: float = 0.0  # running-delta extremes inside the bar
    min_delta: float = 0.0
    cvd: float = 0.0        # session cumulative delta at bar close
    buy_vol: float = 0.0
    sell_vol: float = 0.0
    unknown_vol: float = 0.0
    unknown_levels: dict = field(default_factory=dict)   # price -> unknown-side volume traded at that price
    ver_buy: float = 0.0     # buy / sell volume verified (quote rule on a trade-level row)
    ver_sell: float = 0.0
    quote_vol: float = 0.0   # volume whose side came from the quote / from a price change / from a carried-over guess
    tick_vol: float = 0.0
    carry_vol: float = 0.0
    cvd_verified: float = 0.0  # session cumulative of the verified part
    rcvd: float = 0.0        # rolling cumulative delta over the builder's window, at bar close
    exchange_tick: float | None = None

    @property
    def tick(self) -> float:
        """Earlier name of row_size (auction.py and the tests read it)."""
        return self.row_size

    def key(self, price: float) -> float:
        """Lower edge of the row holding price (row_size = row width): 10-pt rows put 25929.9 in 25920."""
        if self.exchange_tick:  # snap float noise (100.05000000000001) onto the exchange's price grid first
            price = round(round(price / self.exchange_tick) * self.exchange_tick, 8)
        return round(math.floor(price / self.row_size + 1e-6) * self.row_size, 4)

    def add(self, price: float, qty: float, side: int, source: str | None = None, verified: float = 0.0, update_close: bool = True):
        """side: +1 buyer aggressor, -1 seller aggressor, 0 unknown. source: 'quote' | 'tick' | other (a guess). verified: how much of qty is verified."""
        k = self.key(price)
        if side == UNKNOWN:
            self.unknown_levels[k] = self.unknown_levels.get(k, 0.0) + qty
            self.unknown_vol += qty
        else:
            lv = self.levels.setdefault(k, [0.0, 0.0])
            lv[1 if side > 0 else 0] += qty
            if side > 0:
                self.buy_vol += qty
                self.ver_buy += verified
            else:
                self.sell_vol += qty
                self.ver_sell += verified
            self.delta += side * qty
            self.max_delta, self.min_delta = max(self.max_delta, self.delta), min(self.min_delta, self.delta)
        if source == "quote":
            self.quote_vol += qty
        elif source == "tick":
            self.tick_vol += qty
        elif source:
            self.carry_vol += qty
        self.volume += qty
        self.high, self.low = max(self.high, price), min(self.low, price)
        if update_close:
            self.close = price

    def touch(self, price: float, update_close: bool = True):
        """A last price with no volume we can place at it: it still moved the bar's high, low and close."""
        self.high, self.low = max(self.high, price), min(self.low, price)
        if update_close:
            self.close = price

    def add_unplaced(self, qty: float):
        """Volume that traded in this interval at prices we were not told: it counts in the total, in no row and in no side."""
        self.unknown_vol += qty
        self.volume += qty

    @property
    def verified_delta(self) -> float:
        return self.ver_buy - self.ver_sell

    @property
    def estimated_delta(self) -> float:
        return self.delta - self.verified_delta

    @property
    def coverage(self) -> float:
        """Percent of the volume whose side is known (buy or sell)."""
        return round(100.0 * (self.volume - self.unknown_vol) / self.volume, 2) if self.volume else 100.0

    @property
    def poc(self) -> float | None:
        return max(self.levels, key=lambda p: sum(self.levels[p])) if self.levels else None

    def imbalance_detail(self, ratio: float = 3.0, min_vol: float = 0.0, min_opposing: float = 0.0) -> dict:
        """Diagonal imbalances: ask@p vs bid@(p-row) => buy; bid@p vs ask@(p+row) => sell.
        min_vol: least volume on the dominant side. min_opposing: least volume on the opposing side (0 = the earlier rule, where an
        empty opposing row passes any ratio). *_zero lists the rows whose opposing volume is exactly zero: a ratio against nothing is not a measurement."""
        out = {"buy": [], "sell": [], "buy_zero": [], "sell_zero": []}
        for p, (sv, bv) in self.levels.items():
            below = self.levels.get(self.key(p - self.row_size))
            above = self.levels.get(self.key(p + self.row_size))
            if below is not None and bv >= min_vol and bv >= ratio * max(below[0], 1e-9):
                if below[0] == 0:
                    out["buy_zero"].append(p)
                if below[0] >= min_opposing:
                    out["buy"].append(p)
            if above is not None and sv >= min_vol and sv >= ratio * max(above[1], 1e-9):
                if above[1] == 0:
                    out["sell_zero"].append(p)
                if above[1] >= min_opposing:
                    out["sell"].append(p)
        return {k: sorted(v) for k, v in out.items()}

    def imbalances(self, ratio: float = 3.0, min_vol: float = 0.0, min_opposing: float = 0.0):
        d = self.imbalance_detail(ratio, min_vol, min_opposing)
        return d["buy"], d["sell"]

    def stacked(self, prices: list, n: int) -> bool:
        """True if >= n imbalances on consecutive price levels."""
        run, best = 1, 1 if prices else 0
        for a, b in zip(prices, prices[1:]):
            run = run + 1 if abs(b - a - self.row_size) < self.row_size / 2 else 1
            best = max(best, run)
        return best >= n

    def to_dict(self, ratio: float = 3.0, min_vol: float = 0.0, min_opposing: float = 0.0) -> dict:
        d = self.imbalance_detail(ratio, min_vol, min_opposing)
        return {
            "t": self.start, "o": self.open, "h": self.high, "l": self.low, "c": self.close,
            "delta": self.delta, "volume": self.volume, "cvd": self.cvd, "poc": self.poc,
            "levels": {str(p): v for p, v in sorted(self.levels.items())},
            "buy_imb": d["buy"], "sell_imb": d["sell"],
            # added (consumers of the fields above are unaffected)
            "buy_vol": self.buy_vol, "sell_vol": self.sell_vol, "unknown_vol": self.unknown_vol, "coverage": self.coverage,
            "verified_delta": self.verified_delta, "estimated_delta": self.estimated_delta, "cvd_verified": self.cvd_verified, "rcvd": self.rcvd,
            "quote_vol": self.quote_vol, "tick_vol": self.tick_vol, "carry_vol": self.carry_vol,
            "max_delta": self.max_delta, "min_delta": self.min_delta, "progress": self.close - self.open, "range": self.high - self.low,
            "buy_imb_zero": d["buy_zero"], "sell_imb_zero": d["sell_zero"],
            "unknown_levels": {str(p): v for p, v in sorted(self.unknown_levels.items())},
        }


class FootprintBuilder:
    def __init__(self, timeframe_sec: int = 300, row_size: float = 0.05, *, exchange_tick: float | None = None, strict: bool | None = None,
                 reset_at: str = "00:00", rolling_sec: int = 300, tick: float | None = None):
        row_size = tick if tick is not None else row_size   # `tick` is the earlier name of the second argument
        if exchange_tick and (row_size < exchange_tick - 1e-9 or abs(row_size / exchange_tick - round(row_size / exchange_tick)) > 1e-6):
            raise ValueError(f"row size {row_size} is not a whole number of exchange ticks ({exchange_tick})")
        self.tf, self.row_size, self.exchange_tick = timeframe_sec, row_size, exchange_tick
        self.strict = STRICT if strict is None else strict
        h, m = reset_at.split(":")
        self._reset_sec, self.rolling_sec = int(h) * 3600 + int(m) * 60, rolling_sec
        self.bar: FootprintBar | None = None
        self.last_price: float | None = None
        self.last_side = 1
        self.last_ts: float | None = None
        self.cvd = 0.0
        self.cvd_verified = 0.0
        self._flow: deque = deque()   # (ts, signed classified volume) inside the rolling window
        self._roll = 0.0
        self._session = None
        self.late_ticks = self.late_volume = self.out_of_order = self.missing_bars = 0

    @property
    def tick(self) -> float:
        return self.row_size

    def classify_detail(self, price: float, bid: float | None, ask: float | None) -> tuple[int, str]:
        """(BUY | SELL | UNKNOWN, how it was decided: 'quote' | 'tick' | 'carry' | 'none')."""
        usable = (bid and ask and 0 < bid < ask) if self.strict else (bid and ask)   # strict: a locked or crossed quote says nothing
        if usable:
            if price >= ask:
                return BUY, "quote"
            if price <= bid:
                return SELL, "quote"
        if self.last_price is not None:  # tick rule against the previous trade
            if price > self.last_price:
                return BUY, "tick"
            if price < self.last_price:
                return SELL, "tick"
            if not self.strict:
                return self.last_side, "carry"
        elif not self.strict:
            return self.last_side, "carry"
        return UNKNOWN, "none"

    def classify(self, price: float, bid: float | None, ask: float | None) -> int:
        return self.classify_detail(price, bid, ask)[0]

    def _new_session(self):
        self.cvd = self.cvd_verified = self._roll = 0.0
        self.last_price, self.last_side, self.last_ts = None, 1, None   # yesterday's last price must not decide today's first trade
        self._flow.clear()

    def on_trade(self, ts: float, price: float, qty: float, bid=None, ask=None, kind: str | None = None, vq: float | None = None) -> FootprintBar | None:
        """Feed one trade (one tick row). Returns the bar that just closed, if any.
        kind / vq: the row's TRADE_LEVEL ('T') / PACKET_AGGREGATE ('A') kind and the quantity verified at `price` (see quality.py); None = not known."""
        start = int(ts - ts % self.tf)
        if self.bar and start < self.bar.start:   # a late packet belongs to a bar that is already closed: it is counted, never added here
            self.late_ticks += 1
            self.late_volume += qty
            return None
        session = int((ts + 19800 - self._reset_sec) // 86400)
        closed = None
        if self._session is not None and session != self._session:
            closed, self.bar = self.bar, None
            self._new_session()
        self._session = session
        if self.bar and start > self.bar.start:
            closed, self.bar = self.bar, None
        if self.bar is None:
            prev_start = closed.start if closed else None
            if prev_start is not None and start - prev_start > self.tf:
                self.missing_bars += (start - prev_start) // self.tf - 1   # intervals with no trade stay empty: no volume is invented for them
            self.bar = FootprintBar(start, self.row_size, price, price, price, price, exchange_tick=self.exchange_tick)
        in_order = self.last_ts is None or ts >= self.last_ts
        if not in_order:
            self.out_of_order += 1
            in_order = not self.strict   # strict: an older tick inside the bar adds volume but must not move the close or the tick-rule state
        placed, rest = qty, 0.0
        if self.strict and kind == "A":   # only the last traded quantity of an aggregate row is known to be at `price`
            placed = min(qty, vq or 0.0)
            rest = qty - placed
        if placed > 0 or not self.strict:
            side, source = self.classify_detail(price, bid, ask)
            if not in_order and source != "quote":   # without the right order the tick rule means nothing
                side, source = UNKNOWN, "none"
            verified = min(placed, vq if vq is not None else (qty if kind == "T" else 0.0)) if source == "quote" and kind in ("T", "A") else 0.0
            self.bar.add(price, placed, side, source, verified, update_close=in_order)
            if in_order:
                self.last_price, self.last_side = price, (side if side != UNKNOWN else self.last_side)
            self.cvd += side * placed
            self.cvd_verified += side * verified
            if side:
                self._flow.append((ts, side * placed))
                self._roll += side * placed
        else:
            self.bar.touch(price, in_order)
        if rest > 0:
            self.bar.add_unplaced(rest)
        if in_order:
            self.last_ts = ts
        while self._flow and self._flow[0][0] < ts - self.rolling_sec:
            self._roll -= self._flow.popleft()[1]
        self.bar.cvd, self.bar.cvd_verified, self.bar.rcvd = self.cvd, self.cvd_verified, self._roll
        return closed
