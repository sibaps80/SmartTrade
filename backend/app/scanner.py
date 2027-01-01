"""Stock scanner: where the smoothed RSI of every NSE stock that has futures stands on its last closed candle. It only lists; it never trades.

  rsi       RSI(9) of the close
  price     EMA(3) of the RSI   (the script's green "Price" line)
  strength  WMA(21) of the RSI  (the script's red "Strength" line)
  ENTRY     all three are above 50 (BUY) or below 50 (SELL) on this close and were not on the one before
  HOLD      an earlier entry whose three lines are all still on that side
  WATCH     price is beyond strength with the RSI on the same side of 50, but the three are not all there yet
  NONE      anything else

It runs by itself after each candle closes (SLOTS) and on request. Entries are kept in the database.
"""
import asyncio
import time

import httpx
import pandas as pd

from . import db, instruments, tokenstore
from .brokers import dhan as dhan_api
from .indicators import ema, rsi, wma

IST, DAY, HOUR = 19800, 86400, 3600
CLOSE = 15 * 3600 + 40 * 60      # IST second of the day when the day's candles are final (session and closing auction over)
GAP = 0.25                       # seconds between requests: Dhan allows 5 data requests a second
LOOKBACK = {"D": 300, "60": 89}  # calendar days of candles (Dhan gives at most 90 days of intraday per request)

RECENT = 35                      # candles looked back for entries, so hours missed while the app was down are filled in later
SLOTS = {"60": [h * 3600 + 17 * 60 for h in range(10, 16)] + [CLOSE + 120],   # IST second of the day: two minutes after each hourly candle
         "D": [9 * 3600 + 5 * 60, CLOSE + 120]}                               # after the close (provisional), and next morning with the official close
RETRY = 600                      # seconds before a scan that failed as a whole is tried again

STATE: dict[str, dict] = {}      # timeframe -> the latest scan
_task: asyncio.Task | None = None


def analyse(cs: list[tuple]) -> tuple[dict, list[dict]] | None:
    """(where the last of these (time, close) candles stands, the entries among the last RECENT ones); None with too little history."""
    close = pd.Series([c for _, c in cs], dtype=float)
    r = rsi(close, 9)
    price, strength = ema(r, 3), wma(r, 21)
    if len(cs) < 2 or pd.isna(strength.iloc[-2]):
        return None
    lines = pd.concat([r, price, strength], axis=1)
    state = ((lines > 50).all(axis=1).astype(int) - (lines < 50).all(axis=1).astype(int)).tolist()
    at = lambda i: {"t": cs[i][0], "close": cs[i][1], "rsi": round(float(r.iloc[i]), 1), "price": round(float(price.iloc[i]), 1), "strength": round(float(strength.iloc[i]), 1)}
    n = len(cs)
    entries = [{**at(i), "side": state[i]} for i in range(max(1, n - RECENT), n) if state[i] and state[i] != state[i - 1] and not pd.isna(strength.iloc[i - 1])]
    row = {**at(-1), "side": state[-1], "status": "NONE", "since": None, "since_close": None}
    if state[-1]:
        i = n - 1
        while i and state[i - 1] == state[-1]:
            i -= 1
        row.update(status="ENTRY" if i == n - 1 else "HOLD", since=cs[i][0], since_close=cs[i][1])
    else:
        ahead = price.iloc[-1] - strength.iloc[-1]
        side = 1 if ahead > 0 and r.iloc[-1] > 50 else -1 if ahead < 0 and r.iloc[-1] < 50 else 0
        if side:
            row.update(side=side, status="WATCH")
    return row, entries


def closed_hours(candles: list[tuple], now: float) -> list[tuple]:
    """Drops the hourly candle still forming. The last one of the day (15:15) ends with the session, not an hour later."""
    return [(t, c) for t, c in candles if t + HOUR <= now or (now + IST) // DAY > (t + IST) // DAY or (now + IST) % DAY >= CLOSE]


def _today(now: float) -> float:
    return (now + IST) // DAY * DAY - IST


async def candles(token: str, sid: str, tf: str, now: float) -> tuple[list[tuple], bool]:
    """([(time, close)] of closed candles, provisional). Dhan's daily candles end with the previous day: once the session is over, today's close is
    taken from the last hourly candle. That is the last trade, not the official closing price, so it is marked provisional."""
    day = lambda t: time.strftime("%Y-%m-%d", time.gmtime(t + IST))
    async def hourly(days):
        await asyncio.sleep(GAP)
        r = await dhan_api.intraday_history("", token, sid, "NSE_EQ", "EQUITY", 60, f"{day(now - days * DAY)} 09:15:00", f"{day(now)} 23:59:00")
        return closed_hours(list(zip(r.get("timestamp", []), r.get("close", []))), now)
    if tf == "60":
        return await hourly(LOOKBACK[tf]), False
    await asyncio.sleep(GAP)
    r = await dhan_api.daily_history(token, sid, "NSE_EQ", "EQUITY", day(now - LOOKBACK[tf] * DAY), day(now + DAY))
    out = list(zip(r.get("timestamp", []), r.get("close", [])))
    if (now + IST) % DAY < CLOSE:
        return [x for x in out if x[0] < _today(now)], False
    if out and out[-1][0] < _today(now):
        today = [x for x in await hourly(0) if x[0] >= _today(now)]   # empty on a holiday
        if today:
            return out + [(_today(now), today[-1][1])], True
    return out, False


async def _scan(token: str, tf: str, st: dict):
    try:
        stocks = await instruments.fno_stocks()
        st["total"] = len(stocks)
        rows, entries, provisional = [], [], False
        for s in stocks:
            for attempt in (1, 2):
                try:
                    cs, prov = await candles(token, s["sid"], tf, st["started"])
                    if not cs:
                        raise RuntimeError("no candles")
                    provisional = provisional or prov
                    res = analyse(cs)
                    if res:
                        rows.append({"symbol": s["symbol"], **res[0]})
                        entries += [{"symbol": s["symbol"], **e, "provisional": prov and e["t"] == cs[-1][0]} for e in res[1]]
                    break
                except httpx.HTTPStatusError as e:
                    code = e.response.status_code
                    if code in (401, 403):
                        raise RuntimeError(f"Dhan refused the request ({code}): log in again or check the Data API subscription")
                    if code == 429 and attempt == 1:
                        await asyncio.sleep(10)
                        continue
                    st["failed"].append(f"{s['symbol']} ({code})")
                    break
                except Exception as e:  # noqa: BLE001  one stock without data must not stop the scan
                    st["failed"].append(f"{s['symbol']} ({type(e).__name__})")
                    break
            st["done"] += 1
        if not rows:
            raise RuntimeError("no stock returned usable candles")
        st.update(rows=rows, candle=max(x["t"] for x in rows), provisional=provisional, ok=st["started"], scanned=time.time())
    except Exception as e:  # noqa: BLE001
        st["error"] = str(e)[:200]
    st["finished"] = time.time()
    if st["error"]:
        print(f"scanner {tf}: {st['error']}", flush=True)
        return
    print(f"scanner {tf}: {len(rows)} stocks, {sum(x['status'] == 'ENTRY' and x['t'] == st['candle'] for x in rows)} new entries, {len(st['failed'])} without data", flush=True)
    try:
        await db.save_scan(tf, st, entries)
    except Exception as e:  # noqa: BLE001  the page still shows this scan
        print("scanner save:", type(e).__name__, e, flush=True)


def start(token: str, tf: str) -> bool:
    """Starts a scan in the background; False when one is already running. The previous result stays on show until this one is complete."""
    global _task
    if _task and not _task.done():
        return False
    old = STATE.get(tf) or {"rows": [], "candle": None, "provisional": False, "ok": 0, "scanned": None}
    STATE[tf] = {**old, "tf": tf, "started": time.time(), "finished": None, "total": 0, "done": 0, "failed": [], "error": None}
    _task = asyncio.create_task(_scan(token, tf, STATE[tf]))
    return True


def last_slot(tf: str, now: float) -> float:
    """The latest time at or before now when a scan was due (Monday to Friday)."""
    day = _today(now)
    while True:
        past = [day + x for x in SLOTS[tf] if day + x <= now]
        if past and time.gmtime(day + IST).tm_wday < 5:
            return past[-1]
        day -= DAY


def due(tf: str, now: float) -> bool:
    st = STATE.get(tf)
    return not st or (st["ok"] < last_slot(tf, now) and not (st["error"] and now - st["started"] < RETRY))


async def loop():
    """Also catches up after a restart or a late login: a slot counts as done only once a scan started after it has succeeded."""
    while True:
        try:
            login = tokenstore.load()
            for tf in SLOTS:
                if login and due(tf, time.time()):
                    start(login["token"], tf)
        except Exception as e:  # noqa: BLE001
            print("scanner:", type(e).__name__, e, flush=True)
        await asyncio.sleep(20)
