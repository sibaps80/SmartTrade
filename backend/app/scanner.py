"""Stock scanner: a fresh cross of the smoothed RSI on the last closed candle, over every NSE stock that has futures. It only lists; it never trades.

  rsi       RSI(9) of the close
  price     EMA(3) of the RSI   (the script's green "Price" line)
  strength  WMA(21) of the RSI  (the script's red "Strength" line)
  BUY       price crosses above strength with RSI above 50;  SELL  price crosses below strength with RSI below 50
"""
import asyncio
import time

import httpx
import pandas as pd

from . import instruments
from .brokers import dhan as dhan_api
from .indicators import ema, rsi, wma

IST, DAY, HOUR = 19800, 86400, 3600
CLOSE = 15 * 3600 + 40 * 60      # IST second of the day when the day's candles are final (session and closing auction over)
GAP = 0.25                       # seconds between requests: Dhan allows 5 data requests a second
LOOKBACK = {"D": 300, "60": 89}  # calendar days of candles (Dhan gives at most 90 days of intraday per request)

STATE: dict[str, dict] = {}      # timeframe -> the latest scan
_task: asyncio.Task | None = None


def cross(close: list[float]) -> dict | None:
    """The signal on the last of these closes, or None."""
    r = rsi(pd.Series(close, dtype=float), 9)
    price, strength = ema(r, 3), wma(r, 21)
    if len(close) < 2 or pd.isna(strength.iloc[-2]):
        return None
    now, before = price.iloc[-1] - strength.iloc[-1], price.iloc[-2] - strength.iloc[-2]
    side = 1 if now > 0 >= before and r.iloc[-1] > 50 else -1 if now < 0 <= before and r.iloc[-1] < 50 else 0
    if not side:
        return None
    return {"side": side, "close": close[-1], "rsi": round(float(r.iloc[-1]), 1), "price": round(float(price.iloc[-1]), 1), "strength": round(float(strength.iloc[-1]), 1)}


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
        found = []
        for s in stocks:
            for attempt in (1, 2):
                try:
                    cs, prov = await candles(token, s["sid"], tf, st["started"])
                    if not cs:
                        raise RuntimeError("no candles")
                    st["candle"] = max(st["candle"] or 0, cs[-1][0])
                    st["provisional"] = st["provisional"] or prov
                    hit = cross([c for _, c in cs])
                    if hit:
                        found.append({"symbol": s["symbol"], "t": cs[-1][0], **hit})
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
        st["rows"] = sorted((x for x in found if x["t"] == st["candle"]), key=lambda x: (-x["side"], x["symbol"]))   # a halted stock's older candle is not fresh
    except Exception as e:  # noqa: BLE001
        st["error"] = str(e)[:200]
    st["finished"] = time.time()


def start(token: str, tf: str) -> bool:
    """Starts a scan in the background; False when one is already running."""
    global _task
    if _task and not _task.done():
        return False
    STATE[tf] = {"tf": tf, "started": time.time(), "finished": None, "total": 0, "done": 0, "candle": None, "provisional": False, "rows": [], "failed": [], "error": None}
    _task = asyncio.create_task(_scan(token, tf, STATE[tf]))
    return True
