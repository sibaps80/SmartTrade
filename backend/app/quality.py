"""What a recorded tick row can honestly claim, and whether the feed is healthy.

A row is made from ONE Dhan packet: the volume traded since the previous packet, at that packet's last price.
  TRADE_LEVEL      the volume equals the packet's last traded quantity: one trade, at that price.
  PACKET_AGGREGATE more volume than the last traded quantity: several trades. Only the last one (ltq) is known to be at
                   the price; the rest traded at prices the packet does not tell us. It is never "verified at the last price".
Nothing here changes the stored volume: the recorder still keeps every lot (cumulative volume cannot lose volume).
"""
from datetime import datetime, timezone

from .orderflow import auction

TRADE_LEVEL, PACKET_AGGREGATE = "T", "A"
STALE_MIN, STALE_MAX, STALE_FACTOR = 15.0, 120.0, 20   # seconds: silent for 20x its usual gap (never under 15 s, never over 2 min)


def classify_packet(inc: int, ltq: int) -> tuple[str, int, int]:
    """(kind, quantity verified at the packet's price, confidence 0-100) for a volume increase `inc` and the packet's last traded quantity."""
    if ltq > 0 and inc == ltq:
        return TRADE_LEVEL, ltq, 100
    if 0 < ltq < inc:
        return PACKET_AGGREGATE, ltq, int(100 * ltq / inc)   # confidence = share of the volume known to be at the price
    return PACKET_AGGREGATE, 0, 0                            # no last-quantity, or one larger than the increase: nothing can be claimed


def straddles(prev_ts: float | None, ts: float, tf: int) -> bool:
    """True when the packet window (previous packet -> this one) is not inside one candle: its volume cannot be given to a candle
    from the timestamps we have. An unknown previous packet counts as straddling."""
    return prev_ts is None or int(prev_ts // tf) != int(ts // tf)


def market_open(underlying: str, now: float) -> bool:
    """Inside the market's trading hours (open to the engine's close, IST). Used only to decide when silence means a stale feed."""
    if underlying not in auction.OPENS:
        return False
    t = datetime.fromtimestamp(now + 19800, timezone.utc)
    hm = f"{t.hour:02d}:{t.minute:02d}"
    return t.weekday() < 5 and auction.OPENS[underlying] <= hm < auction.SESSIONS[underlying][1]


class FeedQuality:
    """Counts what is wrong with the packets of each instrument: repeats, out-of-order, gaps and silence."""

    def __init__(self):
        self.s: dict[str, dict] = {}

    def _state(self, sec: str) -> dict:
        return self.s.setdefault(sec, {"packets": 0, "duplicates": 0, "out_of_order": 0, "gaps": 0, "longest_gap": 0.0, "last": None,
                                       "ewma": None, "key": None, "ltt": 0, "vol": None, "skew": None})

    @staticmethod
    def _limit(st: dict) -> float:
        return min(STALE_MAX, max(STALE_MIN, STALE_FACTOR * (st["ewma"] or 1.0)))

    def reconnect(self):
        """A new connection starts new sequences: silence or lower volume across it is not a fault."""
        for st in self.s.values():
            st.update(last=None, key=None, ltt=0, vol=None)

    def observe(self, sec: str, ts: float, ltt: int, ltp: float, vol: int, ltq: int, book: tuple, live: bool = True) -> dict:
        """One packet (any packet, trade or not); live = the market is open, so a long silence before it counts as a gap. Returns {"seq", "prev_ts", "duplicate", "out_of_order", "gap"}."""
        st = self._state(sec)
        prev = st["last"]
        out = {"prev_ts": prev, "duplicate": False, "out_of_order": False, "gap": False}
        key = (ltp, ltq, ltt, vol, book)
        if key == st["key"]:
            out["duplicate"] = True
            st["duplicates"] += 1
        if (ltt and st["ltt"] and ltt < st["ltt"]) or (st["vol"] is not None and st["vol"] / 2 <= vol < st["vol"]):  # volume restarting from near zero is a new session, not disorder
            out["out_of_order"] = True
            st["out_of_order"] += 1
        if prev is not None:
            dt, limit = ts - prev, self._limit(st)
            if live and dt > limit:
                out["gap"] = True
                st["gaps"] += 1
            if live:
                st["longest_gap"] = max(st["longest_gap"], dt)
            st["ewma"] = min(dt, limit) if st["ewma"] is None else 0.9 * st["ewma"] + 0.1 * min(dt, limit)
        st["packets"] += 1
        st["last"], st["key"] = ts, key
        st["ltt"] = max(st["ltt"], ltt) if ltt else st["ltt"]
        st["vol"] = vol if st["vol"] is None else max(st["vol"], vol) if vol >= st["vol"] / 2 else vol
        st["skew"] = round(ts - ltt) if ltt else None
        out["seq"] = st["packets"]
        return out

    def stale(self, sec: str, underlying: str, now: float) -> bool:
        st = self.s.get(sec)
        return bool(st and st["last"] is not None and market_open(underlying, now) and now - st["last"] > self._limit(st))

    def report(self, sec: str) -> dict:
        st = self.s.get(sec) or self._state(sec)
        return {k: st[k] for k in ("packets", "duplicates", "out_of_order", "gaps", "longest_gap", "skew")}
