"""Records every trade of the near-month index/crude futures over ONE Dhan websocket.

Dhan has no historical orderflow, so what is not captured here is gone. Separate from the trading engine.
"""
import asyncio
import json
import struct
import time
from datetime import datetime, timezone

import websockets

from . import db, instruments
from .feed.dhan_feed import FEED, disconnect_reason, parse_full_depth, parse_quote
from .orderflow.footprint import FootprintBuilder

UNDERLYINGS = ["NIFTY", "BANKNIFTY", "SENSEX", "CRUDEOIL"]


def ist_day(ts: float) -> str:
    return datetime.fromtimestamp(ts + 19800, timezone.utc).strftime("%Y-%m-%d")


def roll_day(ts: float) -> int:
    """Changes at 08:00 IST: time to pick up a new contract after an expiry."""
    return int((ts + 19800 - 8 * 3600) // 86400)


class Recorder:
    def __init__(self):
        self.task = None
        self.token = None
        self.state, self.detail = "off", "log in with Dhan to start recording"
        self.info: dict[str, dict] = {}   # security_id -> {underlying, symbol, ticks, last}
        self.buf: list[tuple] = []
        self._vol: dict[str, int] = {}
        self._book: dict[str, tuple] = {}

    def start(self, client_id: str, token: str):
        if self.task and not self.task.done() and token == self.token:
            return
        if self.task:
            self.task.cancel()
        self.token = token
        self.task = asyncio.create_task(self._run(client_id, token))

    def status(self) -> dict:
        return {"state": self.state, "detail": self.detail, "instruments": list(self.info.values()), "unsaved": len(self.buf)}

    def on_packet(self, m: bytes, ts: float):
        """A row is stored only when traded volume goes up, with the quote from BEFORE that trade."""
        q = parse_quote(m)
        if not q or q[0] != 8 or len(m) < 162:
            return
        sec = str(struct.unpack_from("<i", m, 4)[0])
        if sec not in self.info:
            return
        _, ltp, _, vol = q
        last = self._vol.get(sec)
        if last is not None and vol < last / 2:  # cumulative volume restarted: new session
            last = 0
        self._vol[sec] = vol if last is None else max(vol, last)  # out-of-order packets must not double count
        book = self._book.get(sec, (None, None, None, None))
        bids, asks = parse_full_depth(m)
        if bids and asks:
            self._book[sec] = (bids[0][0], asks[0][0], sum(x for _, x in bids), sum(x for _, x in asks))
        # first packet after (re)connect only sets the baseline
        if last is None or vol <= last:
            return
        oi = struct.unpack_from("<i", m, 34)[0]
        self.buf.append((sec, ts, round(ltp, 2), vol - last, *book, oi))
        self.info[sec]["ticks"] += 1
        self.info[sec]["last"] = ts

    async def _subscribe_list(self) -> list[dict]:
        subs, info = [], {}
        for u in UNDERLYINGS:
            rows = await instruments.futures(u, 1)
            if not rows:
                print(f"recorder: no future found for {u}", flush=True)
                continue
            r = rows[0]
            sec = r["dhan_security_id"]
            info[sec] = self.info.get(sec) or {"underlying": u, "symbol": r["symbol"], "ticks": 0, "last": None}
            subs.append({"ExchangeSegment": r["dhan_segment"], "SecurityId": sec})
        self.info = info
        return subs

    async def _flush(self):
        while True:
            await asyncio.sleep(1)
            day = ist_day(time.time())
            rows, self.buf = self.buf, []
            try:
                if rows:
                    await db.save_ticks(rows)
                    await db.save_contracts([(day, i["underlying"], s, i["symbol"]) for s, i in self.info.items() if i["last"] and ist_day(i["last"]) == day])
            except Exception as e:  # noqa: BLE001  keep the rows and retry
                self.buf = rows + self.buf
                self.detail = f"database write failed: {e}"[:160]
                print("recorder:", self.detail, flush=True)

    async def _run(self, client_id: str, token: str):
        flusher = asyncio.create_task(self._flush())
        try:
            while True:
                try:
                    self.state = "connecting"
                    subs = await self._subscribe_list()
                    day = roll_day(time.time())
                    async with websockets.connect(FEED.format(t=token, c=client_id), ping_interval=20, ping_timeout=60, open_timeout=15) as ws:
                        self._vol.clear()
                        self._book.clear()
                        await ws.send(json.dumps({"RequestCode": 21, "InstrumentCount": len(subs), "InstrumentList": subs}))
                        self.state, self.detail = "recording", ""
                        while roll_day(time.time()) == day:
                            try:
                                m = await asyncio.wait_for(ws.recv(), 60)
                            except asyncio.TimeoutError:
                                continue
                            if not isinstance(m, bytes):
                                continue
                            why = disconnect_reason(m)
                            if why:
                                raise ConnectionError(why)
                            self.on_packet(m, time.time())
                except Exception as e:  # noqa: BLE001
                    self.state = "error"
                    self.detail = str(e).replace(token, "***")[:160] or type(e).__name__
                    print(f"recorder: {type(e).__name__}: {self.detail}", flush=True)
                    await asyncio.sleep(10)
        finally:
            flusher.cancel()


def build_history(ticks: list[tuple], tf: int, row: float, ratio: float, min_vol: float) -> dict:
    """ticks: (ts, price, qty, bid, ask[, bid_qty, ask_qty]) in time order -> footprint bars for any timeframe / row size."""
    fb, bars, depth = FootprintBuilder(tf, row), [], None
    for ts, price, qty, bid, ask, *book in ticks:
        closed = fb.on_trade(ts, price, qty, bid, ask)
        if closed:
            bars.append({**closed.to_dict(ratio, min_vol), "depth": depth})
        depth = round(book[0] / book[1], 3) if book and book[0] and book[1] else None
    if fb.bar:
        bars.append({**fb.bar.to_dict(ratio, min_vol), "depth": depth})
    summary = None
    if ticks:
        first, last = ticks[0][0], ticks[-1][0]
        summary = {"ticks": len(ticks), "volume": sum(t[2] for t in ticks), "first": first, "last": last,
                   "empty_minutes": int(last // 60 - first // 60) + 1 - len({int(t[0] // 60) for t in ticks})}
    return {"bars": bars, "summary": summary}
