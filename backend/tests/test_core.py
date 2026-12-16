import asyncio
import numpy as np
import pandas as pd
import pytest
from app import indicators as ind
from app.backtest.data import synthetic
from app.backtest.engine import run_grid, expand_grid
from app.brokers.paper import PaperBroker
from app.config import Settings
from app.engine import Engine
from app.feed.dhan_feed import parse_quote, parse_depth
from app.orderflow.footprint import FootprintBuilder, FootprintBar
from app.orderflow.signals import OFConfig, evaluate

DF = synthetic(20, 5)


def test_indicators_shapes_and_ranges():
    assert ind.rsi(DF.close).dropna().between(0, 100).all()
    assert (ind.atr(DF).dropna() > 0).all()
    a = ind.adx(DF)
    assert a["adx"].dropna().between(0, 100).all()
    bb = ind.bollinger(DF.close)
    assert (bb.upper.dropna() >= bb.lower.dropna()).all()
    v = ind.vwap(DF)
    assert v.notna().all() and (v >= DF.low.min()).all()


def test_rsi_all_up_is_100():
    s = pd.Series(np.arange(1, 50, dtype=float))
    assert ind.rsi(s).iloc[-1] == 100


def test_ema_matches_manual():
    s = pd.Series([1.0, 2, 3, 4, 5])
    assert ind.ema(s, 3).iloc[-1] == pytest.approx(4.0625)


def test_footprint_aggressor_and_delta():
    fb = FootprintBuilder(300, 0.05)
    t0 = 1_700_000_100 - 1_700_000_100 % 300
    fb.on_trade(t0 + 1, 100.05, 10, bid=100.0, ask=100.05)   # buy (at ask)
    fb.on_trade(t0 + 2, 100.00, 4, bid=100.0, ask=100.05)    # sell (at bid)
    closed = fb.on_trade(t0 + 301, 100.0, 1, bid=100.0, ask=100.05)
    assert closed.volume == 14 and closed.delta == 6
    assert closed.levels[100.05] == [0, 10] and closed.levels[100.0] == [4, 0]
    assert fb.bar.start == t0 + 300


def test_imbalance_and_stack():
    b = FootprintBar(0, 1.0, 100, 105, 100, 105)
    for i in range(5):  # buys heavy at 101..104 vs tiny sells one tick below
        b.add(100 + i, 1, -1)
        b.add(101 + i, 50, +1)
    buys, _ = b.imbalances(3, 10)
    assert buys[:3] == [101, 102, 103] and b.stacked(buys, 3)


def test_signal_stacked_long_and_filters():
    b = FootprintBar(0, 1.0, 100, 106, 100, 105)
    for i in range(5):
        b.add(100 + i, 20, -1)
        b.add(101 + i, 200, +1)
    cfg = OFConfig(min_bar_volume=100, min_level_vol=50)
    sig = evaluate(b, cfg, {"vwap": 101.0, "depth_ratio": 1.5})
    assert sig and sig.side == 1 and sig.reason == "stacked_buy_imbalance"
    assert evaluate(b, cfg, {"vwap": 110.0, "depth_ratio": 1.5}) is None   # below VWAP -> no long
    assert evaluate(b, cfg, {"vwap": 101.0, "depth_ratio": 0.5}) is None   # book against us
    assert evaluate(b, OFConfig(adx_min=25, min_bar_volume=100), {"adx": 10}) is None


def test_absorption_short():
    b = FootprintBar(0, 1.0, 100, 110, 100, 101)
    b.add(110, 10, 1); b.add(105, 300, 1); b.add(101, 50, -1)
    s = evaluate(b, OFConfig(min_bar_volume=100, use_vwap=False), {})
    assert s and s.side == -1 and s.reason == "buy_absorption"


def test_dhan_parsers():
    import struct
    pkt = struct.pack("<BHBI", 4, 50, 2, 123) + struct.pack("<fhifiiiffff", 24000.5, 75, 0, 24000.0, 1000, 1, 2, 1, 2, 3, 4)
    assert parse_quote(pkt)[1:] == (24000.5, 75, 1000)
    d = struct.pack("<HBBII", 332, 41, 2, 123, 1) + b"".join(struct.pack("<dII", 100 - i, 10 + i, 1) for i in range(20))
    side, lv = parse_depth(d)
    assert side == "bid" and len(lv) == 20 and lv[0] == (100.0, 10)


def test_backtest_grid_deterministic_and_bounded():
    g = {"fast": [5, 9], "slow": [21], "sl_atr": [1, 2]}
    r1, r2 = run_grid(DF, "ema_cross", g, 75, 1.0), run_grid(DF, "ema_cross", g, 75, 1.0)
    assert len(r1) == 4 and [x["net"] for x in r1] == [x["net"] for x in r2]
    assert r1[0]["net"] >= r1[-1]["net"]
    with pytest.raises(ValueError):
        expand_grid({"a": list(range(2000))})
    with pytest.raises(ValueError):
        run_grid(DF, "ema_cross", {"bogus": [1]})


def test_backtest_trades_flat_by_eod():
    r = run_grid(DF, "bb_reversion", {"bb_n": [20]}, 1, 0)[0]
    for t in r["trade_list"]:
        assert t["entry_time"][:10] == t["exit_time"][:10]


def test_backtest_sl_hit_loses_exactly_sl():
    idx = pd.date_range("2025-01-01 09:15", periods=4, freq="5min")
    df = pd.DataFrame({"open": [100, 100, 100, 90], "high": [100, 101, 100, 90], "low": [100, 99, 99, 80],
                       "close": [100, 100, 100, 85], "volume": 1}, index=idx)
    from app.backtest.engine import simulate
    sig = pd.Series([1, 0, 0, 0], index=idx); atr = pd.Series(2.0, index=idx)
    tr = simulate(df, sig, atr, 1.0, 5.0, 0, 1, 0)
    assert len(tr) == 1 and tr[0][5] == -10  # gap open 90 below SL 98 -> fill at open (gap), pnl = 90-100


def test_engine_paper_flow_on_simulated_ticks():
    import random
    from app.feed import simulator
    random.seed(1)
    s = Settings(paper=True, timeframe_sec=300, row_size=1.0)  # simulated bars span only ~10 points
    s.of = {**s.of, "min_bar_volume": 100, "min_level_vol": 20, "use_vwap": False, "depth_ratio_min": 0}
    events = []

    async def bc(m):
        events.append(m)

    async def go():
        e = Engine(s, PaperBroker(), bc, simulated=True)
        e.running = True
        t = asyncio.create_task(simulator.run(e.on_event, speed=3000, trades_per_sec=400))
        await asyncio.sleep(6)
        t.cancel()
        return e

    e = asyncio.run(go())
    bars = [m for m in events if m["type"] == "bar"]
    assert len(bars) >= 3
    kinds = {m["kind"] for m in events if m["type"] == "event"}
    assert "signal" in kinds, kinds
    for m in events:
        if m.get("kind") == "entry":
            assert m["paper"] is True and m["order"]["broker"] == "paper"


def test_stacked_depth_packets_and_disconnect():
    import struct
    from app.feed.dhan_feed import split_depth, disconnect_reason
    mk = lambda code: struct.pack("<HBBII", 332, code, 2, 1, 1) + b"".join(struct.pack("<dII", 100.0, 1, 1) for _ in range(20))
    assert [parse_depth(p)[0] for p in split_depth(mk(41) + mk(51))] == ["bid", "ask"]
    assert "not subscribed" in disconnect_reason(struct.pack("<BHBIH", 50, 10, 2, 1, 806))


def test_verify_compare():
    from app.verify import compare
    m1 = pd.DataFrame({"ts": [300 + 60 * i for i in range(5)], "open": [10, 11, 12, 13, 14], "high": [15] * 5,
                       "low": [9] * 5, "close": [11, 12, 13, 14, 14.5], "volume": [100] * 5})
    r = compare([{"t": 300, "o": 10, "h": 15, "l": 9, "c": 14.5, "volume": 450}], m1, 300, 0.1)
    assert r["summary"]["bars"] == 1 and r["summary"]["median_vol_pct"] == 90.0
    assert r["rows"][0]["d_close"] == 0


def test_bar_message_is_valid_json_during_indicator_warmup():
    import json
    out = []

    async def bc(m):
        out.append(json.dumps(m, allow_nan=False))  # raises on NaN, like the browser's JSON.parse

    async def go():
        e = Engine(Settings(paper=True), PaperBroker(), bc, simulated=True)
        e.running = True
        for ts, px in ((900, 100.0), (901, 101.0), (1201, 102.0)):
            await e.on_event({"type": "trade", "ts": ts, "price": px, "qty": 10})

    asyncio.run(go())
    assert any('"type": "bar"' in m for m in out)


def test_ten_point_rows_match_dext_grouping():
    b = FootprintBar(0, 10, 25920, 25920, 25920, 25920)
    for px in (25920.0, 25929.9, 25930.0):
        b.add(px, 1, 1)
    assert b.levels == {25920: [0, 2], 25930: [0, 1]}


def test_crude_full_packet_depth_pnl_and_hours():
    import struct
    from app.feed.dhan_feed import parse_full_depth
    pkt = struct.pack("<BHBI", 8, 162, 5, 1) + bytes(54) + b"".join(struct.pack("<iihhff", 10, 20, 1, 1, 5500 - i, 5501 + i) for i in range(5))
    bids, asks = parse_full_depth(pkt)
    assert bids[0] == (5500.0, 10) and asks[0] == (5501.0, 20) and len(bids) == 5

    async def bc(m):
        pass

    s = Settings(lot_size=1, lots=1, multiplier=100)
    s.inst = {"dhan_segment": "MCX_COMM"}
    e = Engine(s, PaperBroker(), bc)
    e.pos = {"side": 1, "qty": 1, "entry": 5500.0}
    assert e.pnl(5510.0)["unrealized"] == 1000.0
    assert e._in_window(1_700_000_000 - 1_700_000_000 % 86400 + 13 * 3600 + 30 * 60)  # 19:00 IST
    day = 1_700_000_000 - 1_700_000_000 % 86400   # UTC midnight; IST = UTC + 5:30
    ist = lambda h, m: day + (h * 60 + m) * 60 - 19800
    assert e._in_window(ist(9, 0)) and not e._in_window(ist(8, 59)) and e._in_window(ist(22, 59)) and not e._in_window(ist(23, 0))
    assert e.squareoff_at == "23:15"
    idx = Engine(Settings(), PaperBroker(), bc)    # indexes: 09:30 to 15:00, square off 15:15
    assert not idx._in_window(ist(9, 0)) and idx._in_window(ist(14, 59)) and not idx._in_window(ist(15, 0)) and idx.squareoff_at == "15:15"


def test_demo_login_is_off_unless_enabled(monkeypatch):
    import asyncio
    from fastapi import HTTPException, Response
    from app import main
    monkeypatch.setattr(main, "DEMO", False)
    with pytest.raises(HTTPException) as e:
        asyncio.run(main.login_demo(Response()))
    assert e.value.status_code == 403 and asyncio.run(main.auth_options()) == {"demo": False}
    monkeypatch.setattr(main, "DEMO", True)
    assert asyncio.run(main.login_demo(Response())) == {"ok": True}
