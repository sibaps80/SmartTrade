"""Dhan live feeds: Market Feed v2 (trades via quote packets) + 20-level depth.

NOTE: binary layouts follow DhanHQ v2 docs as I know them (little-endian). Verify against
the current docs / a live session before trusting in production.
"""
import asyncio
import json
import struct
import time
import websockets

FEED = "wss://api-feed.dhan.co?version=2&token={t}&clientId={c}&authType=2"
DEPTH = "wss://depth-api-feed.dhan.co/twentydepth?token={t}&clientId={c}&authType=2"


def parse_quote(msg: bytes):
    """Return (code, ltp, ltq, volume) for Ticker(2)/Quote(4)/Full(8) packets, else None."""
    if len(msg) < 16:
        return None
    code = msg[0]
    if code == 2:
        ltp = struct.unpack_from("<f", msg, 8)[0]
        return code, ltp, 0, 0
    if code in (4, 8) and len(msg) >= 50:
        ltp, ltq, _ltt, _atp, vol = struct.unpack_from("<fhifi", msg, 8)
        return code, ltp, ltq, vol
    return None


DISCONNECT_REASONS = {805: "too many active websocket connections", 806: "Data APIs not subscribed on this Dhan account",
                      807: "access token expired", 808: "authentication failed", 809: "access token invalid", 810: "client ID invalid"}


def disconnect_reason(msg: bytes) -> str | None:
    """Reason text if this is a Dhan disconnect packet (market feed code 50 at byte 0, depth at byte 2)."""
    if len(msg) >= 10 and msg[0] == 50:
        code = struct.unpack_from("<H", msg, 8)[0]
    elif len(msg) >= 14 and msg[2] == 50:
        code = struct.unpack_from("<H", msg, 12)[0]
    else:
        return None
    return f"Dhan disconnected the feed: {DISCONNECT_REASONS.get(code, 'code ' + str(code))}"


def split_depth(msg: bytes):
    """One websocket message may stack several depth packets; split on the length header."""
    off = 0
    while off + 12 <= len(msg):
        length = struct.unpack_from("<H", msg, off)[0]
        if length < 12:
            break
        yield msg[off:off + length]
        off += length


def parse_full_depth(msg: bytes):
    """5-level depth inside a Full (code 8) packet -> (bids, asks). Used for MCX, which has no 20-level feed."""
    if len(msg) < 162 or msg[0] != 8:
        return None
    bids, asks = [], []
    for i in range(5):
        bq, aq, _bo, _ao, bp, ap = struct.unpack_from("<iihhff", msg, 62 + i * 20)
        if bp > 0:
            bids.append((round(bp, 2), bq))
        if ap > 0:
            asks.append((round(ap, 2), aq))
    return bids, asks


def parse_depth(msg: bytes):
    """Return (side, [(price, qty), ...]) for one 20-level depth packet; side 'bid'|'ask'."""
    if len(msg) < 12 + 16:
        return None
    feed_code = msg[2]
    side = "bid" if feed_code == 41 else "ask" if feed_code == 51 else None
    if not side:
        return None
    levels = []
    for i in range(20):
        off = 12 + i * 16
        if off + 16 > len(msg):
            break
        price, qty, _orders = struct.unpack_from("<dII", msg, off)
        if price > 0:
            levels.append((price, qty))
    return side, levels


async def run(client_id: str, token: str, security_id: str, segment: str, emit):
    """emit(event: dict) — events: {'type':'trade',ts,price,qty} / {'type':'depth',bids,asks}."""
    sub = lambda code: json.dumps({"RequestCode": code, "InstrumentCount": 1,
                                   "InstrumentList": [{"ExchangeSegment": segment, "SecurityId": str(security_id)}]})

    async def status(name, state, detail=""):
        await emit({"type": "feed", "name": name, "state": state, "detail": detail})

    async def connect_loop(name, url, request_code, handle, on_connect=lambda: None):
        while True:
            try:
                await status(name, "connecting")
                async with websockets.connect(url.format(t=token, c=client_id), ping_interval=20, ping_timeout=60, open_timeout=15) as ws:
                    on_connect()
                    await ws.send(sub(request_code))
                    await status(name, "subscribed")
                    async for m in ws:
                        if not isinstance(m, bytes):
                            continue
                        why = disconnect_reason(m)
                        if why:
                            raise ConnectionError(why)
                        await handle(m)
                raise ConnectionError("server closed the connection")
            except Exception as e:  # noqa: BLE001  (CancelledError is not an Exception, so stop() still works)
                # never include the URL: it carries the access token
                detail = str(e).replace(token, "***")[:160] or type(e).__name__
                print(f"feed {name}: {type(e).__name__}: {detail}", flush=True)
                await status(name, "error", detail)
                await asyncio.sleep(10)

    last_vol = None
    book = {"bid": [], "ask": []}

    async def on_trade(m):
        nonlocal last_vol
        q = parse_quote(m)
        if not q:
            return
        _, ltp, ltq, vol = q
        qty = (vol - last_vol) if (last_vol is not None and vol) else ltq
        if vol:
            last_vol = max(vol, last_vol or 0)  # an out-of-order packet must not cause double counting
        if qty and qty > 0:
            await emit({"type": "trade", "ts": time.time(), "price": round(ltp, 2), "qty": qty})

    async def on_full(m):
        # trade first, so it is classified against the quote from BEFORE this packet
        await on_trade(m)
        d = parse_full_depth(m)
        if d:
            await emit({"type": "depth", "bids": d[0], "asks": d[1]})

    def reset_volume():
        # after a reconnect, don't book all volume traded during the gap as one huge trade
        nonlocal last_vol
        last_vol = None

    async def on_depth(m):
        for pkt in split_depth(m):
            d = parse_depth(pkt)
            if d:
                book[d[0]] = d[1]
                await emit({"type": "depth", "bids": book["bid"], "asks": book["ask"]})

    if segment == "MCX_COMM":
        await connect_loop("ticks+depth5", FEED, 21, on_full, reset_volume)
    else:
        await asyncio.gather(connect_loop("ticks", FEED, 17, on_trade, reset_volume), connect_loop("depth", DEPTH, 23, on_depth))
