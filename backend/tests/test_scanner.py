import asyncio
import calendar
import itertools
import math
import random

import httpx
import pandas as pd
import pytest

from app import instruments, scanner
from app.orderflow import kavach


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
    return [(i, c, c, c, c) for i, c in enumerate(wave(n))]


def deg(now, before):
    return math.degrees(math.atan((now - before) / 3 * scanner.SCALE))


def is_fan(n):
    """Every condition but price above 50."""
    (r, e, w), (r1, _, w1), (r3, _, w3) = pine(wave(n)), pine(wave(n - 1)), pine(wave(n - 3))
    return r > e > w and r > 50 > w > w1 and r - w > r1 - w1 and deg(r, r3) - deg(w, w3) >= 30


def above(n):
    return pine(wave(n))[1] > 50


def start_of(n):
    """The candle count where the rsi went above 50."""
    while pine(wave(n - 1))[0] > 50:
        n -= 1
    return n


def kind_of(n):
    if is_fan(n) and above(n):
        return None if any(is_fan(j) and above(j) for j in range(start_of(n), n)) else "ENTRY"
    return "EARLY" if is_fan(n) and not any(is_fan(j) for j in range(start_of(n), n)) else None


def test_status_and_signals_match_the_pine_formulas():
    seen, KIND = set(), {n: kind_of(n) for n in range(100, 260)}
    for n in range(150, 260):
        row, entries, flags = scanner.analyse(cands(n))
        r, e, w = pine(wave(n))
        r3, _, w3 = pine(wave(n - 3))
        assert (row["rsi"], row["price"], row["strength"], row["angle"]) == pytest.approx((r, e, w, deg(r, r3) - deg(w, w3)), abs=0.11)
        k = start_of(n) if r > 50 else None
        since = next((j for j in range(k, n + 1) if KIND[j] == "ENTRY"), k if min(e, w) > 50 else None) if k else None
        want = KIND[n] or ("HOLD" if since else "WATCH" if w < 50 and e > w else "NONE")
        assert row["status"] == want
        assert row["above"] == (k - 1 if k else None)
        since = n if want == "EARLY" else since
        assert (row["since"], row["since_close"]) == ((since - 1, wave(n)[since - 1]) if since else (None, None))
        assert [(x["t"], x["kind"]) for x in entries] == [(j - 1, KIND[j]) for j in range(n - scanner.RECENT + 1, n + 1) if KIND[j]]
        assert all(f[99:] == [KIND[j] == kind for j in range(100, n + 1)] for kind, f in flags.items())
        seen.add(want)
    assert seen == {"ENTRY", "EARLY", "HOLD", "WATCH", "NONE"}


def test_only_an_entry_with_a_kavach_bullish_on_its_candle_is_marked(monkeypatch):
    n = next(n for n in range(150, 260) if kind_of(n) == "ENTRY")
    def mark(*signals):
        monkeypatch.setattr(kavach, "replay", lambda bars, tf, cfg: ([{"t": t, "side": side} for t, side in signals], []))
        row, entries, _ = scanner.analyse(cands(n))
        return row["kavach"], [e["t"] for e in entries if e["kavach"]]
    assert mark((n - 1, 1)) == (True, [n - 1])
    assert mark((n - 1, -1)) == mark((n - 2, 1)) == mark() == (False, [])
    early = next(n for n in range(150, 260) if kind_of(n) == "EARLY")
    monkeypatch.setattr(kavach, "replay", lambda bars, tf, cfg: ([{"t": early - 1, "side": 1}], []))
    assert scanner.analyse(cands(early))[0]["kavach"] is False


def test_paper_trade_exits():
    def go(*bars, goal=10):        # the candle before the entry has its low at 92; bars after the entry candle: (open, high, low, close)
        tr = scanner.trade([(-1, 95, 96, 92, 95), (0, 96, 99, 94, 99)] + [(i, *b) for i, b in enumerate(bars, 1)], 1, goal)
        assert tr["stop"] == 92 and tr["goal"] == goal
        return tr["state"], tr["exit_t"], tr["exit"], tr["pct"]
    flat = (100, 101, 99, 100)
    assert go() == ("WAIT", None, None, None)
    assert go(flat, (100, 105, 99, 104)) == ("OPEN", None, None, 3.65) and go(flat, (100, 105, 99, 104), goal=5) == ("TARGET", 2, 105, 4.65)
    assert go(flat, (105, 111, 104, 108)) == ("TARGET", 2, 110.0, 9.65)
    assert go((100, 100, 91, 95)) == ("STOP", 1, 92, -8.35)                   # on the day it was bought
    assert go(flat, (100, 111, 91, 100)) == ("STOP", 2, 92, -8.35)            # both touched: the stop
    assert go(flat, (85, 90, 84, 88)) == ("STOP", 2, 85, -15.35)              # opened below the stop: sold at the open
    assert go(flat, (115, 116, 90, 95)) == ("TARGET", 2, 115, 14.65)          # opened above the target
    assert go(*[flat] * 39) == ("OPEN", None, None, -0.35) and go(*[flat] * 45) == ("TIME", 40, 100, -0.35)


def test_paper_trades_come_one_at_a_time_and_stay_open_to_change_until_final():
    flat, win = (100, 101, 99, 100), (100, 111, 99, 108)
    cs = [(i, *b) for i, b in enumerate([(100, 101, 90, 100), (100, 101, 90, 100), flat, win, flat, flat, win])]
    cs[2] = (2, 100, 101, 95, 100)
    run = lambda entries, after=0, prov=False: [(x["t"], x["state"], x["final"]) for x in scanner.paper(cs, [i in entries for i in range(7)], 10, after, prov)]
    assert run({1, 2, 3}) == [(1, "TARGET", True), (3, "TARGET", True)]       # the entry during a trade is skipped, the one on its exit candle is not
    assert run({1, 3}, prov=True) == [(1, "TARGET", True), (3, "TARGET", False)]
    assert run({1, 3}, after=3) == [(3, "TARGET", True)] and run({6}) == [(6, "WAIT", False)]


def test_too_little_history_gives_nothing():
    assert all(scanner.analyse(cands(n)) is None for n in (0, 1, 20, 30))


def test_a_finished_day_comes_from_the_quote_until_its_official_candle_is_there(monkeypatch):
    day = lambda d, c: (ts(d), c, c, c, c)
    def serve(*rows):
        async def f(*a):
            return dict(zip(("timestamp", "open", "high", "low", "close"), map(list, zip(*rows))))
        monkeypatch.setattr(scanner.dhan_api, "daily_history", f)
    monkeypatch.setattr(scanner, "GAP", 0)
    q = {"last_price": 4.0, "last_trade_time": "01/01/2027 15:59:59", "ohlc": {"open": 3.0, "high": 9.0, "low": 1.5, "close": 2.0}}
    get = lambda at, quote=q: asyncio.run(scanner.candles("t", "1", ts(at), quote))
    old = [day("2026-12-30", 1.0), day("2026-12-31", 2.0)]
    serve(*old)
    new = (old + [(ts("2027-01-01"), 3.0, 9.0, 1.5, 4.0)], True)
    assert get("2027-01-01 13:00") == (old, False)                                                      # still trading
    assert get("2027-01-01 16:00") == get("2027-01-02 00:05") == get("2027-01-04 09:05") == new         # also after midnight and over the weekend
    assert get("2027-01-01 16:00", None) == (old, False) and get("2027-01-01 16:00", {**q, "ohlc": {**q["ohlc"], "open": 0}}) == (old, False)
    assert get("2027-01-01 16:00", {**q, "last_trade_time": "31/12/2026 15:59:59"}) == (old, False)     # a holiday: no trade today
    serve(*old, day("2027-01-01", 5.0))                                                                 # the official candle is there: use it
    assert get("2027-01-01 20:00") == (old + [day("2027-01-01", 5.0)], False)


def scan(monkeypatch, answers, prov=False, kept=()):
    """Runs a whole scan; answers: symbol -> list of results (candles or an exception) for its successive requests. Returns (state, saved entries, saved trades)."""
    saved, traded = [], {}
    async def stocks():
        return [{"symbol": k, "sid": k} for k in answers]
    async def quotes(client_id, token, segment, sids):
        return {}
    async def candles(token, sid, now, quote):
        a = answers[sid].pop(0)
        if isinstance(a, int):
            req = httpx.Request("POST", "http://x")
            raise httpx.HTTPStatusError("x", request=req, response=httpx.Response(a, request=req))
        return a, prov
    async def nosleep(_):
        return None
    async def save(tf, st, entries, trades):
        saved.extend(entries)
        traded.update(trades)
    async def load(key):
        return list(kept) if key == "T5" else []
    monkeypatch.setattr(instruments, "fno_stocks", stocks)
    monkeypatch.setattr(scanner, "candles", candles)
    monkeypatch.setattr(scanner.dhan_api, "day_quotes", quotes)
    monkeypatch.setattr(scanner.asyncio, "sleep", nosleep)
    monkeypatch.setattr(scanner.db, "save_scan", save)
    monkeypatch.setattr(scanner.db, "scan_trades", load)
    async def go():
        assert scanner.start({"client_id": "c", "token": "t"}) and not scanner.start({})     # one scan at a time
        await scanner._task
        return scanner.STATE[scanner.KEY], saved, traded
    return asyncio.run(go())


def test_a_scan_reports_every_stock_and_asks_again_for_failures(monkeypatch):
    monkeypatch.setattr(scanner, "STATE", {})
    monkeypatch.setattr(scanner, "PAPER_FROM", 0)
    n = next(n for n in range(150, 260) if kind_of(n) == "ENTRY" and sum(e["kind"] == "ENTRY" for e in scanner.analyse(cands(n))[1]) > 1)
    r, saved, traded = scan(monkeypatch, {"RETRY": [429, cands(n)], "A": [cands(n)], "BAD": [500, 500], "EMPTY": [[], []]}, prov=True)
    assert [(x["symbol"], x["status"]) for x in r["rows"]] == [("A", "ENTRY"), ("RETRY", "ENTRY")] and r["done"] == 2 and r["total"] == 4 and r["finished"] and not r["error"]
    assert r["failed"] == ["BAD (500)", "EMPTY (RuntimeError)"] and r["candle"] == n - 1
    assert {e["t"] for e in saved if e["provisional"]} == {n - 1} and len(saved) > 2     # only today's close is provisional, not the earlier entries
    assert set(traded) == {"T5", "T10", "E5", "E10"} and all({x["symbol"] for x in t} == {"A", "RETRY"} for t in traded.values())
    assert all((x["kind"], x["goal"]) == ({"T": "ENTRY", "E": "EARLY"}[k[0]], int(k[1:])) for k, t in traded.items() for x in t)
    last = traded["T5"][-1]["t"]
    for answers, why in (({"A": [401]}, "log in again"), ({"A": [500, 500]}, "no stock"),
                         ({"A": [cands(n)], **{f"X{i}": [400] for i in range(12)}}, "refused 10 stocks in a row")):     # a failed scan keeps the last good result and saves nothing
        bad, saved, _ = scan(monkeypatch, answers)
        assert why in bad["error"] and bad["rows"] == r["rows"] and bad["ok"] == r["ok"] and not saved
    _, _, traded = scan(monkeypatch, {"A": [cands(n)]}, kept=[{"symbol": "A", "final": True, "exit_t": last}, {"symbol": "A", "final": False, "exit_t": None}])
    assert [x["t"] for x in traded["T5"]] == [last] and len(traded["T10"]) > 1      # finished trades are not made again; each target has its own


def test_when_scans_are_due(monkeypatch):
    slot = lambda at: scanner.last_slot(ts(at))
    assert slot("2027-01-01 15:41") == ts("2027-01-01 09:05") and slot("2027-01-01 15:42") == ts("2027-01-01 15:42")
    assert slot("2027-01-03 12:00") == slot("2027-01-04 09:04") == ts("2027-01-01 15:42") and slot("2027-01-04 09:05") == ts("2027-01-04 09:05")     # weekend: Friday's last
    st = lambda ok, started, error=None: monkeypatch.setattr(scanner, "STATE", {scanner.KEY: {"ok": ts(ok), "started": ts(started), "error": error}})
    due = lambda at: scanner.due(ts(at))
    monkeypatch.setattr(scanner, "STATE", {"D": {}, "60": {}})      # results of the earlier rule do not count
    assert due("2027-01-01 15:45")
    st("2027-01-01 15:42", "2027-01-01 15:42")
    assert not due("2027-01-01 15:45")
    st("2027-01-01 15:30", "2027-01-01 15:30")                  # a scan by hand before the close does not replace the scheduled one
    assert due("2027-01-01 15:45")
    st("2027-01-01 09:05", "2027-01-01 15:42", "401")          # failed: again after ten minutes, not every 20 seconds
    assert not due("2027-01-01 15:45") and due("2027-01-01 15:52")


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
