import pytest

from app.orderflow import kavach as kv


def bar(t, o, h, l, c, volume=100):
    return {"t": t, "o": o, "h": h, "l": l, "c": c, "volume": volume}


def flat(n, px=100.0, t0=0, tf=300):
    return [bar(t0 + i * tf, px, px + 0.5, px - 0.5, px) for i in range(n)]


def test_true_range_and_rma_seed():
    bars = [bar(0, 10, 12, 9, 11), bar(1, 11, 13, 10, 12), bar(2, 12, 12.5, 8, 9)]
    assert kv.true_range(bars) == [3, 3, 4.5]                       # first bar: high - low; then the gap to the previous close counts
    a = kv.atr(bars, 2)
    assert a[0] is None and a[1] == 3 and a[2] == (3 * 1 + 4.5) / 2   # seeded with the simple average of the first 2, then Wilder


def test_sma_and_ema_start_after_the_first_n_values():
    assert kv.sma([1, 2, 3, 4], 3) == [None, None, 2, 3]
    e = kv.ema([1, 2, 3, 4], 3)
    assert e[:2] == [None, None] and e[2] == 2 and e[3] == 0.5 * 4 + 0.5 * 2   # alpha = 2 / (3 + 1)


def test_supertrend_reads_down_until_price_leaves_the_upper_band_then_up_and_back():
    up = [bar(i, 100 + i, 101 + i, 99 + i, 100.5 + i) for i in range(30)]
    line, d = kv.supertrend(up, 1.5, 3)
    assert line[0] is None and line[1] is None and d[0] == 1 and d[2] == 1      # no ATR yet / first valid bar is a down trend
    assert d[-1] == -1 and line[-1] < up[-1]["c"]                              # a steady rise: up trend, the line sits under price
    down = up + [bar(30 + i, 130 - 2 * i, 130.5 - 2 * i, 128 - 2 * i, 128.5 - 2 * i) for i in range(12)]
    line, d = kv.supertrend(down, 1.5, 3)
    assert d[-1] == 1 and line[-1] > down[-1]["c"]                             # then a fall flips it: line above price
    assert all(line[i] <= line[i + 1] + 1e-9 for i in range(5, 29) if d[i] == -1 and d[i + 1] == -1)   # the lower band only ratchets up


CFG = dict(flip_mode="MA cross", ma_type="SMA", ma_len=3, use_time=False, sl_type="Signal candle high/low")


def series():
    """closes 10,10,10 (sma 10), then 9: close below the average = down flip, trigger = that candle's low (8.5)."""
    return [bar(0, 10, 10.5, 9.5, 10), bar(1, 10, 10.5, 9.5, 10), bar(2, 10, 10.5, 9.5, 10),
            bar(3, 10, 10.0, 8.5, 9),            # flip down: trigger = low 8.5
            bar(4, 9, 9.2, 8.6, 8.8),            # closes 8.8 > 8.5: not through the trigger
            bar(5, 8.8, 8.9, 8.0, 8.2)]         # closes 8.2 < 8.5: BEARISH


def test_flip_sets_a_trigger_and_a_close_through_it_is_the_signal_not_before():
    sigs, trades = kv.replay(series()[:5], 1, kv.KavachCfg(**CFG))
    assert sigs == [] and trades == []
    sigs, trades = kv.replay(series(), 1, kv.KavachCfg(**CFG))
    assert sigs == [{"t": 5, "side": -1, "trigger": 8.5, "flip_t": 3}]
    [t] = trades
    assert (t["side"], t["entry"], t["stop"], t["result"]) == (-1, 8.2, 8.9, "open")   # stop = high of the signal candle
    assert t["pts"] == 0.0 and t["r"] == 0.0


def test_wick_mode_breaks_on_the_extreme_not_the_close():
    bars = series()[:5] + [bar(5, 8.8, 8.9, 8.4, 8.7)]     # low 8.4 pierces 8.5, close 8.7 does not
    assert kv.replay(bars, 1, kv.KavachCfg(**CFG))[0] == []
    assert [s["t"] for s in kv.replay(bars, 1, kv.KavachCfg(**CFG, brk_mode="Wick"))[0]] == [5]


def test_an_opposite_flip_cancels_the_unbroken_trigger():
    bars = series()[:5] + [bar(5, 8.8, 11, 8.8, 10.9)]     # closes far above the average: flips up before the trigger was broken
    sigs, _ = kv.replay(bars + [bar(6, 10.9, 11.5, 10.8, 11.4)], 1, kv.KavachCfg(**CFG))
    assert [(s["t"], s["side"], s["trigger"]) for s in sigs] == [(6, 1, 11)]       # the new trigger is the flip candle's high


def test_stop_exit_fills_at_the_stop_or_at_the_open_when_the_candle_gaps_through():
    base = series()
    _, [t] = kv.replay(base + [bar(6, 8.2, 8.95, 8.1, 8.5)], 1, kv.KavachCfg(**CFG))   # touches 8.9 (stop of the short)
    assert (t["exit"], t["pts"], t["r"]) == ("stop", -0.7, -1.0)
    _, [t] = kv.replay(base + [bar(6, 9.3, 9.5, 9.0, 9.1)], 1, kv.KavachCfg(**CFG))    # opens above the stop: filled at the open
    assert (t["pts"], round(t["r"], 2)) == (round(-(9.3 - 8.2), 4), round(-1.1 / 0.7, 2))


def test_stop_is_not_checked_on_the_entry_candle_and_a_winner_runs_to_the_opposite_signal():
    base = series()
    mid = [bar(6, 8.2, 8.3, 7.5, 7.6), bar(7, 7.6, 7.7, 7.0, 7.1)]
    _, [t] = kv.replay(base + mid, 1, kv.KavachCfg(**CFG))
    assert t["result"] == "open" and t["pts"] == round(8.2 - 7.1, 4) and t["r"] == round(1.1 / 0.7, 2)
    up = [bar(8, 7.1, 11, 7.1, 10.9), bar(9, 10.9, 11.6, 10.8, 11.5)]   # flips up, then breaks its high: BULLISH closes the short and goes long
    sigs, trades = kv.replay(base + mid + up, 1, kv.KavachCfg(**{**CFG, "sl_buf": 100}))    # (a far stop: the rally candle itself would otherwise stop the short out)
    assert kv.replay(base + mid + up, 1, kv.KavachCfg(**CFG))[1][0]["exit"] == "stop"
    short, long = trades
    assert (short["exit"], short["exit_t"], short["pts"]) == ("opposite signal", 9, round(8.2 - 11.5, 4))
    assert (long["side"], long["entry"], long["t"]) == (1, 11.5, 9)    # reversed on the same candle


def test_vwap_filter_blocks_a_breakout_on_the_wrong_side_of_vwap():
    up = [bar(0, 100, 120, 100, 100, volume=1000), bar(1, 100, 100.5, 99.5, 100), bar(2, 100, 100.5, 99.5, 100),
          bar(3, 100, 101.2, 99.9, 100.5), bar(4, 100.5, 102, 100.4, 101.8)]
    assert [s["side"] for s in kv.replay(up, 1, kv.KavachCfg(**CFG))[0]] == [1]
    assert kv.replay(up, 1, kv.KavachCfg(**CFG, use_vwap=True))[0] == []          # the day's vwap is near 106: a long below it is not signalled
    assert [s["side"] for s in kv.replay(series(), 1, kv.KavachCfg(**CFG, use_vwap=True))[0]] == [-1]   # a short below vwap passes


def test_trading_hours_gate_entries_and_square_off_closes_the_trade():
    day0 = -19800 + 86400 * 20                      # 00:00 IST of some day
    t = lambda hh, mm: day0 + hh * 3600 + mm * 60
    mk = lambda times, rows: [bar(t(*tm), *r) for tm, r in zip(times, rows)]
    rows = [(10, 10.5, 9.5, 10)] * 3 + [(10, 10.0, 8.5, 9), (9, 9.2, 8.6, 8.8), (8.8, 8.9, 8.0, 8.2), (8.2, 8.3, 7.5, 7.6), (7.6, 7.7, 7.0, 7.1)]
    cfg = dict(CFG, use_time=True, t_start=915, t_last=1500, t_exit=1520)
    inside = mk([(14, 0), (14, 5), (14, 10), (14, 15), (14, 20), (14, 25), (15, 10), (15, 15)], rows)
    sigs, trades = kv.replay(inside, 300, kv.KavachCfg(**cfg))
    assert [x["exit"] for x in trades] == ["square-off"] and trades[0]["exit_t"] == t(15, 15) and trades[0]["pts"] == round(8.2 - 7.1, 4)
    late = mk([(14, 40), (14, 45), (14, 50), (14, 55), (15, 0), (15, 5), (15, 10), (15, 15)], rows)
    sigs, trades = kv.replay(late, 300, kv.KavachCfg(**cfg))
    assert len(sigs) == 1 and trades == []           # the signal candle opens at 15:05, after the last entry time
    early = mk([(8, 0), (8, 5), (8, 10), (8, 15), (8, 20), (8, 25), (8, 30), (8, 35)], rows)
    assert kv.replay(early, 300, kv.KavachCfg(**cfg))[1] == []


def test_stop_types_and_the_wrong_side_fallback():
    bars = series()
    cfg = lambda **k: kv.KavachCfg(**{**CFG, **k})
    assert kv.replay(bars, 1, cfg(sl_type="Previous candle high/low"))[1][0]["stop"] == 9.2   # high of bar 4 (above the 8.2 entry)
    assert kv.replay(bars, 1, cfg(sl_buf=0.3))[1][0]["stop"] == pytest.approx(9.2)             # signal high 8.9 + buffer
    # the previous candle's high at or below the entry cannot protect a short: fall back to the signal candle's high (Wick mode makes it possible)
    odd = bars[:4] + [bar(4, 8.52, 8.55, 8.51, 8.53), bar(5, 8.53, 8.7, 8.4, 8.6)]
    sig, [t] = kv.replay(odd, 1, cfg(sl_type="Previous candle high/low", brk_mode="Wick"))
    assert (t["entry"], t["stop"]) == (8.6, 8.7)


def test_atr_stop_needs_the_atr_and_never_trades_without_it():
    bars = series()
    assert kv.replay(bars, 1, kv.KavachCfg(**{**CFG, "sl_type": "ATR"}))[1] == []      # fewer than 14 bars: no ATR(14) yet
    long_hist = flat(30, 100.0) + [bar(30 + i, *r) for i, r in enumerate([(100, 100.5, 99.5, 100), (100, 100, 98.5, 99), (99, 99.2, 98.6, 98.8), (98.8, 98.9, 98.0, 98.2)])]
    sig, [t] = kv.replay(long_hist, 1, kv.KavachCfg(**{**CFG, "sl_type": "ATR", "sl_mult": 1.5}))
    assert t["side"] == -1 and t["stop"] > t["entry"] and t["stop"] == pytest.approx(t["entry"] + 1.5 * kv.atr(long_hist, 14)[-1])


def test_replay_is_causal_and_deterministic():
    bars = series() + [bar(6, 8.2, 8.95, 8.1, 8.5)]
    a = kv.replay(bars, 1, kv.KavachCfg(**CFG))
    assert a == kv.replay(bars, 1, kv.KavachCfg(**CFG))
    longer = kv.replay(bars + [bar(7, 8.5, 9, 8.4, 8.9)], 1, kv.KavachCfg(**CFG))
    assert longer[0][:len(a[0])] == a[0] and longer[1][:len(a[1])] == a[1]
    assert kv.replay([], 1) == ([], [])


def test_flow_confirms_with_the_delta_of_three_candles_over_the_volume_whose_side_is_known():
    def run(deltas, coverage=None):
        bars = [{**b, "delta": d, "coverage": coverage} for b, d in zip(series(), deltas)]
        [x] = kv.with_flow(bars, 1, kv.KavachCfg(**CFG))
        return x["flow"], x["known"], x["ok"]
    assert run([0, 0, 0, -30, -30, -30]) == (0.3, 100, True)        # a SELL with net selling of 90 in 300
    assert run([0, 0, 0, -30, -30, -28]) == (0.29, 100, False)
    assert run([-99, -99, -99, 30, 30, 30]) == (-0.3, 100, False)   # buyers were aggressive; older candles do not count
    assert run([0, 0, 0, -20, -20, -20], 50) == (0.4, 50, True)     # half of the volume has no known side: 60 of 150
    assert run([0, 0, 0, 0, 0, 0], 0) == (0.0, 0, False)


def test_scan_flow_uses_earlier_days_and_closed_candles_and_never_reaches_the_traded_signals(monkeypatch):
    import asyncio
    from app import main
    saved, seen, reads = {}, [], []
    start = 1_800_000_000 // 86400 * 86400 - 19800
    mk = lambda t: {**bar(t, 10, 11, 9, 10), "delta": 0, "coverage": 100}
    async def load_ticks(sid, a, b, meta=False): reads.append(sid); return []
    async def save(u, since, trades): saved[u] = (since, trades)
    def flow(bars, tf, cfg):
        seen.append(([b["t"] for b in bars], cfg.t_exit))
        return [{"t": t, "side": 1, "entry": 100.0, "stop0": 99.0, "r": 1.0, "result": "open"} for t in (start - 600, start + 300)]
    monkeypatch.setattr(main.db, "load_ticks", load_ticks)
    monkeypatch.setattr(main.db, "save_flow_trades", save)
    monkeypatch.setattr(main, "build_history", lambda *a: {"bars": [mk(start - 600)]})
    monkeypatch.setattr(main.kavach, "with_flow", flow)
    monkeypatch.setattr(main.time, "time", lambda: start + 700)     # the candle of start + 600 is still forming
    monkeypatch.setattr(main, "_warm", {})
    before = dict(main.SIGNALS)
    rec = [{"day": f"2027-01-0{k}", "security_id": str(k), "underlying": "CRUDEOIL"} for k in (6, 5, 4, 3, 2)] + [{"day": "2027-01-05", "security_id": "x", "underlying": "NIFTY"}]
    async def once():
        await main.scan_flow("CRUDEOIL", start, await main.earlier_bars("CRUDEOIL", "2027-01-06", rec, main.OFConfig()), [mk(start + 300), mk(start + 600)])
    for _ in range(2):
        asyncio.run(once())
    assert reads == ["3", "4", "5"]                                 # the last three sessions, oldest first, read once
    assert seen[0] == ([start - 600] * 3 + [start + 300], 2320)
    since, [x] = saved["CRUDEOIL"]                                  # only today's trade
    assert since == start and x["t"] == start + 300 and x["u"] == "CRUDEOIL" and x["net"] < x["r"]
    assert main.SIGNALS == before


def test_tag_says_whether_our_signal_goes_with_the_kavach_trend():
    up = [bar(i, 100 + i, 101 + i, 99 + i, 100.5 + i) for i in range(30)]
    down = up + [bar(30 + i, 130 - 2 * i, 130.5 - 2 * i, 128 - 2 * i, 128.5 - 2 * i) for i in range(12)]
    sigs = [{"t": 29, "side": 1}, {"t": 29, "side": -1}, {"t": 41, "side": -1}, {"t": 41, "side": 1}]
    kv.tag(sigs, down)
    assert [x["kavach"] for x in sigs] == [True, False, True, False]
