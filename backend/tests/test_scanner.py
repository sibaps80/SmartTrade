import asyncio
import calendar
import itertools
import random

import httpx
import pandas as pd
import pytest

from app import instruments, scanner


def ts(s):
    return calendar.timegm(pd.Timestamp(s).timetuple()) - 19800


def pine(close):
    """RSI(9), EMA(3) and WMA(21) written out the way Pine defines them (averages seeded with a simple mean)."""
    up, dn = [max(b - a, 0) for a, b in zip(close, close[1:])], [max(a - b, 0) for a, b in zip(close, close[1:])]
    u, d, r = sum(up[:9]) / 9, sum(dn[:9]) / 9, []
    for i in range(8, len(up)):
        if i > 8:
            u, d = (u * 8 + up[i]) / 9, (d * 8 + dn[i]) / 9
        r.append(100 - 100 / (1 + u / d))
    e = sum(r[:3]) / 3
    for x in r[3:]:
        e = (e + x) / 2
    return r[-1], e, sum(x * (i + 1) for i, x in enumerate(r[-21:])) / 231


RNG = random.Random(3)
WALK = [100 + x for x in itertools.accumulate(RNG.gauss(0, 1) for _ in range(260))]


def wave(n):
    return WALK[:n]


def test_crosses_match_the_pine_formulas_and_are_listed_once():
    hits = []
    for n in range(120, 260):
        h = scanner.cross(wave(n))
        (r, e, w), (_, e0, w0) = pine(wave(n)), pine(wave(n - 1))
        side = 1 if e > w and e0 <= w0 and r > 50 else -1 if e < w and e0 >= w0 and r < 50 else 0
        assert (h["side"] if h else 0) == side
        if h:
            hits.append(n)
            assert (h["rsi"], h["price"], h["strength"]) == pytest.approx((r, e, w), abs=0.06)
    assert len(hits) >= 4 and {scanner.cross(wave(n))["side"] for n in hits} == {1, -1}
    sides = {n: scanner.cross(wave(n))["side"] for n in hits}
    assert not any(sides.get(n + 1) == side for n, side in sides.items())     # the same cross is not listed again on the next candle


def test_too_little_history_gives_nothing():
    assert all(scanner.cross(wave(n)) is None for n in (0, 1, 20, 30))


def test_the_hourly_candle_still_forming_is_dropped():
    c = [(ts("2027-01-01 13:15"), 1.0), (ts("2027-01-01 14:15"), 2.0), (ts("2027-01-01 15:15"), 3.0)]
    last = lambda at: scanner.closed_hours([x for x in c if x[0] <= ts(at)], ts(at))[-1][1]
    assert last("2027-01-01 15:14") == 1.0 and last("2027-01-01 15:15") == 2.0
    assert last("2027-01-01 15:35") == 2.0 and last("2027-01-01 15:40") == 3.0 and last("2027-01-02 09:00") == 3.0


def serve(monkeypatch, daily, hourly):
    async def d(*a):
        return {"timestamp": [ts(x) for x, _ in daily], "close": [c for _, c in daily]}
    async def h(*a):
        return {"timestamp": [ts(x) for x, _ in hourly], "close": [c for _, c in hourly]}
    monkeypatch.setattr(scanner.dhan_api, "daily_history", d)
    monkeypatch.setattr(scanner.dhan_api, "intraday_history", h)
    monkeypatch.setattr(scanner, "GAP", 0)


def test_daily_uses_todays_close_only_after_the_session(monkeypatch):
    get = lambda at: asyncio.run(scanner.candles("t", "1", "D", ts(at)))
    serve(monkeypatch, [("2026-12-30", 1.0), ("2026-12-31", 2.0)], [("2027-01-01 14:15", 3.0), ("2027-01-01 15:15", 4.0)])
    assert get("2027-01-01 13:00") == ([(ts("2026-12-30"), 1.0), (ts("2026-12-31"), 2.0)], False)
    cs, prov = get("2027-01-01 16:00")
    assert cs[-1] == (ts("2027-01-01"), 4.0) and len(cs) == 3 and prov
    serve(monkeypatch, [("2026-12-31", 2.0)], [])                                      # a holiday: nothing traded today
    assert get("2027-01-01 16:00") == ([(ts("2026-12-31"), 2.0)], False)
    serve(monkeypatch, [("2026-12-31", 2.0), ("2027-01-01", 5.0)], [("2027-01-01 15:15", 4.0)])   # the official close is there: use it
    assert get("2027-01-01 20:00")[0][-1] == (ts("2027-01-01"), 5.0) and not get("2027-01-01 20:00")[1]


def scan(monkeypatch, answers):
    """Runs a whole scan; answers: symbol -> list of results (candles or an exception) for its successive requests."""
    async def stocks():
        return [{"symbol": k, "sid": k} for k in answers]
    async def candles(token, sid, tf, now):
        a = answers[sid].pop(0)
        if isinstance(a, int):
            req = httpx.Request("POST", "http://x")
            raise httpx.HTTPStatusError("x", request=req, response=httpx.Response(a, request=req))
        return a, False
    async def nosleep(_):
        return None
    monkeypatch.setattr(instruments, "fno_stocks", stocks)
    monkeypatch.setattr(scanner, "candles", candles)
    monkeypatch.setattr(scanner.asyncio, "sleep", nosleep)
    async def go():
        assert scanner.start("t", "D") and not scanner.start("t", "60")     # one scan at a time
        await scanner._task
        return scanner.STATE["D"]
    return asyncio.run(go())


def test_a_scan_lists_fresh_crosses_and_survives_failures(monkeypatch):
    n = next(n for n in range(120, 260) if scanner.cross(wave(n)))
    cs = [(i, c) for i, c in enumerate(wave(n))]
    r = scan(monkeypatch, {"HIT": [cs], "RETRY": [429, cs], "BAD": [500], "EMPTY": [[]], "HALTED": [[(t - 1, c) for t, c in cs]]})
    assert [x["symbol"] for x in r["rows"]] == ["HIT", "RETRY"] and r["done"] == r["total"] == 5 and r["finished"] and not r["error"]
    assert r["failed"] == ["BAD (500)", "EMPTY (RuntimeError)"]
    r = scan(monkeypatch, {"A": [401], "B": [cs]})
    assert "log in again" in r["error"] and r["finished"] and r["done"] == 0


def test_fno_stocks_are_the_cash_shares_of_running_futures(monkeypatch):
    rows = [("NSE", "FUTSTK", "BAJAJ-AUTO-JAN2099-FUT", "1", "2099-01-29", None), ("NSE", "FUTSTK", "OLD-JAN2020-FUT", "2", "2020-01-29", None),
            ("NSE", "EQUITY", "BAJAJ-AUTO", "3", None, "EQ"), ("NSE", "EQUITY", "BAJAJ-AUTO", "4", None, "N1"), ("BSE", "EQUITY", "BAJAJ-AUTO", "5", None, "A"),
            ("NSE", "EQUITY", "OLD", "6", None, "EQ"), ("NSE", "FUTSTK", "011NSETEST-JAN2099-FUT", "7", "2099-01-29", None), ("NSE", "EQUITY", "011NSETEST", "8", None, "EQ")]
    d = pd.DataFrame(rows, columns=["SEM_EXM_EXCH_ID", "SEM_INSTRUMENT_NAME", "sym", "SEM_SMST_SECURITY_ID", "exp", "SEM_SERIES"])
    d["exp"] = pd.to_datetime(d["exp"])
    async def load():
        return d
    monkeypatch.setattr(instruments, "_load", load)
    assert asyncio.run(instruments.fno_stocks()) == [{"symbol": "BAJAJ-AUTO", "sid": "3"}]
