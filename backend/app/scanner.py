"""Stock scanner: where the smoothed RSI of every NSE stock that has futures stands on its last closed daily candle, with paper trades on its entries.
It never sends an order.

  rsi       RSI(9) of the close
  price     EMA(3) of the RSI   (the script's green "Price" line)
  strength  WMA(21) of the RSI  (the script's red "Strength" line)
  angle     between the rsi and the strength line, in degrees, from their average move over 3 candles at a fixed chart scale (SCALE)
  ENTRY     the lines fan out from low: rsi > price > strength, rsi and price above 50, strength below 50 but rising, the gap between rsi and strength
            widening, angle at least ANGLE. Only the first such candle since the rsi went above 50
  EARLY     the same, but price is not above 50 yet: the average lags when the rsi jumps. An ENTRY may or may not follow
  HOLD      rsi has stayed above 50 since an entry, or all three are above 50
  WATCH     price above strength and strength below 50, without a signal on this candle
  NONE      anything else

An ENTRY is marked (kavach) when KAVACH, with the script's default settings on the same daily candles, gives its BULLISH signal that day. The mark is for
information: it changes no signal and no trade.

Paper trades: every ENTRY and EARLY from PAPER_FROM on is bought at the next candle's open and sold at the target, at the low of the candle before the signal, or at the
close of candle HOLD_DAYS. Each kind of signal and each of TARGETS is followed on its own, one trade at a time per stock. They are worked out again from the candles on every scan until their exit candle is final.
It runs by itself twice a trading day (SLOTS) and on request. Entries and trades are kept in the database.
"""
import asyncio
import calendar
import math
import time

import httpx
import pandas as pd

from . import db, instruments, tokenstore
from .brokers import dhan as dhan_api
from .indicators import ema, rsi, wma
from .orderflow import kavach

IST, DAY = 19800, 86400
CLOSE = 15 * 3600 + 40 * 60      # IST second of the day when the day's candles are final (session and closing auction over)
GAP = 0.25                       # seconds between requests: Dhan allows 5 data requests a second
GIVE_UP = 10                     # stocks refused in a row: Dhan is refusing everything (it answers 400 when asked too much), so stop and try later
PAUSE = 30                       # seconds before the stocks that failed are asked for again
LOOKBACK = 300                   # calendar days of candles
RECENT = 35                      # candles looked back for entries, so days missed while the app was down are filled in later
SLOTS = [9 * 3600 + 5 * 60, CLOSE + 120]   # IST second of the day: after the close (provisional), and next morning with the official close
KEY = "D3"                       # marks this rule's results in the database; rows under other keys come from earlier rules
SCALE = 3.68 / 12                # pixels per RSI point / pixels per candle on the chart the angle was read from
ANGLE = 30
PAPER_FROM = 1798741800          # 1 Jan 2027, IST midnight: the candle of the day the rule was fixed, so every trade is on prices not seen before
TARGETS, HOLD_DAYS = (5, 10), 40   # %, trading days
COST = 0.35                      # % for a round trip: taxes, charges and slippage, as in the backtest
RETRY = 600                      # seconds before a scan that failed as a whole is tried again

STATE: dict[str, dict] = {}      # KEY -> the latest scan
_task: asyncio.Task | None = None


def analyse(cs: list[tuple]) -> tuple[dict, list[dict], dict[str, list[bool]]] | None:
    """(where the last of these (time, open, high, low, close) candles stands, the signals among the last RECENT ones, for each kind of signal: given or not on every candle);
    None with too little history."""
    close = pd.Series([c[4] for c in cs], dtype=float)
    r = rsi(close, 9)
    price, strength = ema(r, 3), wma(r, 21)
    if len(cs) < 2 or pd.isna(strength.iloc[-2]):
        return None
    gap, slope = r - strength, lambda x: ((x - x.shift(3)) / 3 * SCALE).map(math.atan).map(math.degrees)
    angle = slope(r) - slope(strength)
    fan = (r > 50) & (r > price) & (price > strength) & (strength < 50) & (strength > strength.shift()) & (gap > gap.shift()) & (angle >= ANGLE)
    run = (r <= 50).cumsum()     # only the first one since the rsi went above 50 counts
    first = lambda x: x & (x.groupby(run).cumsum() == 1)
    signals = {"ENTRY": first(fan & (price > 50)).tolist(), "EARLY": (first(fan) & (price <= 50)).tolist()}
    entry, early = signals.values()
    bars = [{"t": t, "o": o, "h": h, "l": l, "c": c} for t, o, h, l, c in cs]
    bullish = {x["t"] for x in kavach.replay(bars, DAY, kavach.KavachCfg(use_time=False))[0] if x["side"] > 0}
    lines = {"rsi": r, "price": price, "strength": strength, "angle": angle}
    at = lambda i: {"t": cs[i][0], "close": cs[i][4], "kavach": entry[i] and cs[i][0] in bullish, **{k: round(float(x.iloc[i]), 1) if pd.notna(x.iloc[i]) else None for k, x in lines.items()}}
    n = len(cs)
    row = {**at(n - 1), "status": "NONE", "since": None, "since_close": None}
    start = n                    # where the rsi went above 50
    while start and r.iloc[start - 1] > 50:
        start -= 1
    row["above"] = cs[start][0] if start < n else None
    since = next((i for i in range(start, n) if entry[i]), start if start < n and price.iloc[-1] > 50 and strength.iloc[-1] > 50 else None)
    if since is not None:
        row.update(status="ENTRY" if entry[-1] else "HOLD", since=cs[since][0], since_close=cs[since][4])
    elif early[-1]:
        row.update(status="EARLY", since=cs[-1][0], since_close=cs[-1][4])
    elif strength.iloc[-1] < 50 and price.iloc[-1] > strength.iloc[-1]:
        row["status"] = "WATCH"
    return row, [{**at(i), "side": 1, "kind": k} for i in range(max(0, n - RECENT), n) for k, x in signals.items() if x[i]], signals


def trade_keys() -> dict[str, tuple[str, int]]:
    """What marks a set of paper trades in the database -> (kind of signal, target)."""
    return {f"{c}{g}": (k, g) for c, k in (("T", "ENTRY"), ("E", "EARLY")) for g in TARGETS}


def trade(cs: list[tuple], i: int, goal: int) -> dict:
    """The paper trade on the signal at candle i, as far as the candles go. A candle that touches both the stop and the target counts as the stop."""
    stop = cs[i - 1][3]
    tr = {"t": cs[i][0], "goal": goal, "stop": stop, "state": "WAIT", "buy_t": None, "buy": None, "exit_t": None, "exit": None, "last": None, "pct": None, "days": 0}
    for k, (t, o, h, l, c) in enumerate(cs[i + 1:i + 1 + HOLD_DAYS], 1):
        if k == 1:
            tr.update(state="OPEN", buy_t=t, buy=o)
        target = tr["buy"] * (1 + goal / 100)
        state, x = ("TARGET", o) if k > 1 and o >= target else ("STOP", min(o, stop)) if l <= stop else ("TARGET", target) if h >= target else \
                   ("TIME", c) if k == HOLD_DAYS else ("OPEN", None)
        tr.update(state=state, last=c, days=k, pct=round(((x or c) / tr["buy"] - 1) * 100 - COST, 2))
        if x:
            return {**tr, "exit_t": t, "exit": round(x, 2)}
    return tr


def paper(cs: list[tuple], entry: list[bool], goal: int, after: float, provisional: bool) -> list[dict]:
    """The stock's trades on entries from candle time `after` on, one at a time. final = its exit cannot change any more."""
    out, i = [], 0
    while i < len(cs):
        if entry[i] and cs[i][0] >= after:
            tr = trade(cs, i, goal)
            out.append({**tr, "final": tr["exit_t"] is not None and not (provisional and tr["exit_t"] == cs[-1][0])})
            if not tr["exit_t"]:
                break
            i += tr["days"]      # a new entry may come on the candle that closed the last trade
        else:
            i += 1
    return out


def _today(now: float) -> float:
    return (now + IST) // DAY * DAY - IST


async def candles(token: str, sid: str, now: float, quote: dict | None) -> tuple[list[tuple], bool]:
    """([(time, open, high, low, close)] of closed daily candles, provisional). Dhan publishes a day's candle only some time after midnight: until then the last
    finished day is taken from the stock's quote. Its close is the last price, which can still differ from the official one, so it is marked provisional."""
    day = lambda t: time.strftime("%Y-%m-%d", time.gmtime(t + IST))
    over = lambda t: t < _today(now) or (now + IST) % DAY >= CLOSE     # that day's session has ended
    await asyncio.sleep(GAP)
    r = await dhan_api.daily_history(token, sid, "NSE_EQ", "EQUITY", day(now - LOOKBACK * DAY), day(now + DAY))
    out = [x for x in zip(*(r.get(k, []) for k in ("timestamp", "open", "high", "low", "close"))) if over(x[0])]
    if out and quote:
        traded, q = calendar.timegm(time.strptime(quote["last_trade_time"][:10], "%d/%m/%Y")) - IST, quote["ohlc"]
        bar = (q["open"], q["high"], q["low"], quote["last_price"])
        if out[-1][0] < traded and over(traded) and all(bar):
            return out + [(traded, *bar)], True
    return out, False


async def _scan(login: dict, st: dict):
    try:
        todo = await instruments.fno_stocks()
        st["total"] = len(todo)
        rows, entries, trades, provisional = [], [], {key: [] for key in trade_keys()}, False
        after = {}                        # (trade key, stock) -> where its last finished trade ended
        for key in trades:
            for x in await db.scan_trades(key):
                if x["final"]:
                    after[key, x["symbol"]] = max(after.get((key, x["symbol"]), 0), x["exit_t"])
        quotes = await dhan_api.day_quotes(login["client_id"], login["token"], "NSE_EQ", [s["sid"] for s in todo])
        refused = 0
        for last in (False, True):        # the second round asks again for the stocks that failed in the first
            failed = []
            for s in todo:
                try:
                    cs, prov = await candles(login["token"], s["sid"], st["started"], quotes.get(s["sid"]))
                    if not cs:
                        raise RuntimeError("no candles")
                    provisional = provisional or prov
                    res = analyse(cs)
                    if res:
                        rows.append({"symbol": s["symbol"], **res[0]})
                        entries += [{"symbol": s["symbol"], **e, "provisional": prov and e["t"] == cs[-1][0]} for e in res[1]]
                        marked = {e["t"] for e in res[1] if e["kavach"]}
                        for key, (kind, g) in trade_keys().items():
                            trades[key] += [{"symbol": s["symbol"], "kind": kind, "kavach": x["t"] in marked, **x} for x in paper(cs, res[2][kind], g, after.get((key, s["symbol"]), PAPER_FROM), prov)]
                    st["done"] += 1
                    refused = 0
                except Exception as e:  # noqa: BLE001  one stock without data must not stop the scan
                    http = isinstance(e, httpx.HTTPStatusError)
                    code = e.response.status_code if http else type(e).__name__
                    if code in (401, 403):
                        raise RuntimeError(f"Dhan refused the request ({code}): log in again or check the Data API subscription")
                    failed.append((s, code))
                    refused = refused + 1 if http else 0
                    if refused == GIVE_UP:
                        raise RuntimeError(f"Dhan refused {GIVE_UP} stocks in a row ({code} {e.response.text[:100]}): trying again in {RETRY // 60} minutes")
            if not failed or last:
                break
            print(f"scanner: trying {len(failed)} stocks again:", *(f"{s['symbol']} ({code})" for s, code in failed[:5]), flush=True)
            await asyncio.sleep(PAUSE)
            todo = [s for s, _ in failed]
        st["failed"] = [f"{s['symbol']} ({code})" for s, code in failed]
        if not rows:
            raise RuntimeError("no stock returned usable candles")
        rows.sort(key=lambda x: x["symbol"])
        st.update(rows=rows, candle=max(x["t"] for x in rows), provisional=provisional, ok=st["started"], scanned=time.time())
    except Exception as e:  # noqa: BLE001
        st["error"] = str(e)[:200]
    st["finished"] = time.time()
    if st["error"]:
        print(f"scanner: {st['error']}", flush=True)
        return
    print(f"scanner: {len(rows)} stocks, {sum(x['status'] == 'ENTRY' and x['t'] == st['candle'] for x in rows)} new entries, {sum(x['status'] == 'EARLY' and x['t'] == st['candle'] for x in rows)} early, {len(failed)} without data", flush=True)
    try:
        await db.save_scan(KEY, st, entries, trades)
    except Exception as e:  # noqa: BLE001  the page still shows this scan
        print("scanner save:", type(e).__name__, e, flush=True)


def start(login: dict) -> bool:
    """Starts a scan in the background; False when one is already running. The previous result stays on show until this one is complete."""
    global _task
    if _task and not _task.done():
        return False
    old = STATE.get(KEY) or {"rows": [], "candle": None, "provisional": False, "ok": 0, "scanned": None}
    STATE[KEY] = {**old, "started": time.time(), "finished": None, "total": 0, "done": 0, "failed": [], "error": None}
    _task = asyncio.create_task(_scan(login, STATE[KEY]))
    return True


def last_slot(now: float) -> float:
    """The latest time at or before now when a scan was due (Monday to Friday)."""
    day = _today(now)
    while True:
        past = [day + x for x in SLOTS if day + x <= now]
        if past and time.gmtime(day + IST).tm_wday < 5:
            return past[-1]
        day -= DAY


def due(now: float) -> bool:
    st = STATE.get(KEY)
    return not st or (st["ok"] < last_slot(now) and not (st["error"] and now - st["started"] < RETRY))


async def loop():
    """Also catches up after a restart or a late login: a slot counts as done only once a scan started after it has succeeded."""
    while True:
        try:
            login = tokenstore.load()
            if login and due(time.time()):
                start(login)
        except Exception as e:  # noqa: BLE001
            print("scanner:", type(e).__name__, e, flush=True)
        await asyncio.sleep(20)
