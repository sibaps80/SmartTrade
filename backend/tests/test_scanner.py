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


def cands(n):
    return list(enumerate(wave(n)))


def side_of(n):
    v = pine(wave(n))
    return 1 if min(v) > 50 else -1 if max(v) < 50 else 0


def test_status_and_entries_match_the_pine_formulas():
    seen = set()
    for n in range(150, 260):
        row, entries = scanner.analyse(cands(n))
        (r, e, w), now, before = pine(wave(n)), side_of(n), side_of(n - 1)
        assert (row["rsi"], row["price"], row["strength"]) == pytest.approx((r, e, w), abs=0.06)
        watch = 1 if e > w and r > 50 else -1 if e < w and r < 50 else 0
        want = ("ENTRY" if now != before else "HOLD", now) if now else ("WATCH", watch) if watch else ("NONE", 0)
        assert (row["status"], row["side"]) == want
        seen.add(want)
        assert [(x["t"], x["side"]) for x in entries] == [(k - 1, side_of(k)) for k in range(n - scanner.RECENT + 1, n + 1) if side_of(k) and side_of(k) != side_of(k - 1)]
        if now:      # since = the close where all three got there
            k = row["since"] + 1
            assert all(side_of(j) == now for j in range(k, n + 1)) and side_of(k - 1) != now and row["since_close"] == wave(n)[k - 1]
    assert {(s, d) for s in ("ENTRY", "HOLD", "WATCH") for d in (1, -1)} <= seen


def test_too_little_history_gives_nothing():
    assert all(scanner.analyse(cands(n)) is None for n in (0, 1, 20, 30))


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


def scan(monkeypatch, answers, prov=False):
    """Runs a whole scan; answers: symbol -> list of results (candles or an exception) for its successive requests. Returns (state, saved entries)."""
    saved = []
    async def stocks():
        return [{"symbol": k, "sid": k} for k in answers]
    async def candles(token, sid, tf, now):
        a = answers[sid].pop(0)
        if isinstance(a, int):
            req = httpx.Request("POST", "http://x")
            raise httpx.HTTPStatusError("x", request=req, response=httpx.Response(a, request=req))
        return a, prov
    async def nosleep(_):
        return None
    async def save(tf, st, entries):
        saved.extend(entries)
    monkeypatch.setattr(instruments, "fno_stocks", stocks)
    monkeypatch.setattr(scanner, "candles", candles)
    monkeypatch.setattr(scanner.asyncio, "sleep", nosleep)
    monkeypatch.setattr(scanner.db, "save_scan", save)
    async def go():
        assert scanner.start("t", "D") and not scanner.start("t", "60")     # one scan at a time
        await scanner._task
        return scanner.STATE["D"], saved
    return asyncio.run(go())


def test_a_scan_reports_every_stock_and_survives_failures(monkeypatch):
    monkeypatch.setattr(scanner, "STATE", {})
    n = next(n for n in range(150, 260) if side_of(n) and side_of(n) != side_of(n - 1))
    r, saved = scan(monkeypatch, {"A": [cands(n)], "RETRY": [429, cands(n)], "BAD": [500], "EMPTY": [[]]}, prov=True)
    assert [(x["symbol"], x["status"]) for x in r["rows"]] == [("A", "ENTRY"), ("RETRY", "ENTRY")] and r["done"] == r["total"] == 4 and r["finished"] and not r["error"]
    assert r["failed"] == ["BAD (500)", "EMPTY (RuntimeError)"] and r["candle"] == n - 1
    assert {e["t"] for e in saved if e["provisional"]} == {n - 1} and len(saved) > 2     # only today's close is provisional, not the earlier entries
    for answers, why in (({"A": [401]}, "log in again"), ({"A": [500]}, "no stock")):     # a failed scan keeps the last good result and saves nothing
        bad, saved = scan(monkeypatch, answers)
        assert why in bad["error"] and bad["rows"] == r["rows"] and bad["ok"] == r["ok"] and not saved


def test_when_scans_are_due(monkeypatch):
    slot = lambda tf, at: scanner.last_slot(tf, ts(at))
    assert slot("60", "2027-01-01 10:16") == ts("2026-12-31 15:42") and slot("60", "2027-01-01 10:17") == ts("2027-01-01 10:17")
    assert slot("60", "2027-01-01 15:41") == ts("2027-01-01 15:17") and slot("60", "2027-01-03 12:00") == ts("2027-01-01 15:42")     # Sunday: Friday's last
    assert slot("D", "2027-01-04 09:04") == ts("2027-01-01 15:42") and slot("D", "2027-01-04 09:05") == ts("2027-01-04 09:05")
    st = lambda ok, started, error=None: monkeypatch.setattr(scanner, "STATE", {"60": {"ok": ts(ok), "started": ts(started), "error": error}})
    now = ts("2027-01-01 11:20")
    monkeypatch.setattr(scanner, "STATE", {})
    assert scanner.due("60", now)
    st("2027-01-01 11:17", "2027-01-01 11:17")
    assert not scanner.due("60", now)
    st("2027-01-01 11:10", "2027-01-01 11:10")                  # a scan by hand before the candle closed does not replace the scheduled one
    assert scanner.due("60", now)
    st("2027-01-01 10:17", "2027-01-01 11:17", "401")          # failed: again after ten minutes, not every 20 seconds
    assert not scanner.due("60", now) and scanner.due("60", ts("2027-01-01 11:27"))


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
