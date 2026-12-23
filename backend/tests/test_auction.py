from app.orderflow import auction
from app.orderflow.signals import OFConfig


def bar(i, o, h, l, c, levels):
    return {"t": i * 300, "o": o, "h": h, "l": l, "c": c, "levels": {str(float(p)): v for p, v in levels.items()},
            "delta": sum(b - s for s, b in levels.values()), "volume": sum(s + b for s, b in levels.values())}


# an hour of balance: value centred on 102, edges about 100..104
BALANCE = [bar(i, 102, 104, 100, 102, {100: [5, 5], 101: [10, 10], 102: [30, 30], 103: [10, 10], 104: [5, 5]}) for i in range(12)]
CFG = OFConfig(stack=2)


def run(extra, depth=None):
    bars = BALANCE + [dict(b, depth=depth) for b in extra]
    return auction.run(bars, 1.0, 300, CFG, now=10**9)


def test_value_area():
    fb = auction.FootprintBar(0, 1.0, 100, 104, 100, 102, {100.0: [5, 5], 101.0: [10, 10], 102.0: [30, 30], 103.0: [10, 10], 104.0: [5, 5]})
    assert auction.value_area([fb], 1.0) == (101.0, 102.5, 104.0)


def test_breakout_buy_then_target():
    breakout = bar(12, 103, 107, 103, 107, {103: [1, 5], 104: [2, 30], 105: [3, 60], 106: [2, 70], 107: [1, 40]})
    later = bar(13, 107, 130, 106, 129, {129: [1, 1]})
    [s] = run([breakout, later])
    assert (s["side"], s["setup"], s["entry"], s["stop"], s["result"], s["r"]) == (1, "breakout from value", 107, 102, "target", 2.0)
    assert run([breakout], depth=0.5) == []   # book leans against the buy


def test_absorption_at_value_low_then_stop():
    # value 103..110 with the POC at 108; heavy selling below it, yet the bar closes back inside
    levels = {100: [1, 1], **{p: [10, 10] for p in range(101, 108)}, 108: [20, 20], 109: [10, 10], 110: [1, 1]}
    balance = [bar(i, 106, 110, 100, 106, levels) for i in range(12)]
    absorbed = bar(12, 104, 104, 101, 104, {101: [60, 10], 102: [40, 10], 103: [20, 10], 104: [5, 15]})
    [s] = auction.run(balance + [absorbed, bar(13, 104, 104, 90, 91, {91: [1, 1]})], 1.0, 300, CFG, now=10**9)
    assert (s["side"], s["setup"], s["val"], s["stop"], s["target"], s["result"], s["r"]) == (1, "absorption at value edge", 103, 100, 108.5, "stop", -1.0)


def test_no_signal_inside_value_or_before_warmup():
    assert run([bar(12, 102, 103, 101, 102, {101: [50, 1], 102: [1, 50], 103: [1, 50]})]) == []
    assert auction.run(BALANCE[:5], 1.0, 300, CFG, now=10**9) == []


def test_one_dominant_imbalanced_row_counts_as_a_stack():
    # wide rows: only the 100 row is imbalanced (sellers 60 vs 4 above), but it holds most of the volume and delta is -74%
    drop = bar(12, 101, 101, 99, 99, {99: [10, 2], 100: [60, 5], 101: [3, 4]})
    [s] = run([drop])
    assert (s["side"], s["setup"], s["entry"], s["stop"]) == (-1, "breakout from value", 99, 103)


def test_single_imbalanced_row_without_clear_delta_is_not_enough():
    weak = bar(12, 101, 101, 99, 99, {99: [5, 45], 100: [60, 5], 101: [3, 4]})   # delta only -11% of volume
    assert run([weak]) == []


# divergence: wide value 101..105 (POC 102.5); price pushes to a new high on falling CVD, then closes back under that candle's low
WIDE = {100: [10, 10], 101: [30, 30], 102: [50, 50], 103: [30, 30], 104: [20, 20], 105: [10, 10], 106: [10, 10], 107: [8, 8], 108: [5, 5], 109: [3, 3], 110: [2, 2]}
WIDE_BALANCE = [dict(bar(i, 102, 106, 100, 102, WIDE), cvd=0) for i in range(12)]


def divergence_run(h_cvd, b_close=106, b_delta_sells=True):
    small = {107: [20, 20]}
    bars = WIDE_BALANCE + [
        dict(bar(12, 106, 106.5, 105, 106, small), cvd=1000),              # earlier high
        dict(bar(13, 106, 106, 105, 105.5, small), cvd=800),
        dict(bar(14, 106, 106, 105, 105.5, small), cvd=700),
        dict(bar(15, 107, 108, 106.5, 107.2, small), cvd=h_cvd),            # higher high
        dict(bar(16, 107, 107, 105.5, b_close, {105: [70, 20], 106: [60, 30], 107: [10, 5]} if b_delta_sells else {105: [20, 70], 106: [30, 60], 107: [5, 10]}), cvd=h_cvd - 85),
    ]
    return auction.run(bars, 1.0, 300, CFG, now=10**9)


def test_delta_divergence_sell_at_a_new_high():
    [s] = divergence_run(h_cvd=600)
    assert (s["side"], s["setup"], s["entry"], s["stop"], s["target"]) == (-1, "delta divergence at high", 106, 109, 102.5)
    assert s["divergence"] == {"extreme": 108, "cvd": 600, "prev_extreme": 106.5, "prev_cvd": 1000}


def test_no_divergence_when_cvd_confirms_the_high_or_price_has_not_turned():
    assert divergence_run(h_cvd=1200) == []                 # CVD made a higher high too: a real push
    assert divergence_run(h_cvd=600, b_close=106.8) == []   # still above the extreme candle's low
    assert divergence_run(h_cvd=600, b_delta_sells=False) == []   # buyers still in control


def test_divergence_buy_at_a_new_low():
    # mirror image: lower low on a higher CVD, then a close back above that candle's high
    mirror = lambda x: dict(x, o=200 - x["o"], h=200 - x["l"], l=200 - x["h"], c=200 - x["c"], cvd=-x["cvd"], delta=-x["delta"],
                            levels={str(200 - float(p)): v[::-1] for p, v in x["levels"].items()})
    bars = [mirror(b) for b in (WIDE_BALANCE + [
        dict(bar(12, 106, 106.5, 105, 106, {107: [20, 20]}), cvd=1000), dict(bar(13, 106, 106, 105, 105.5, {107: [20, 20]}), cvd=800),
        dict(bar(14, 106, 106, 105, 105.5, {107: [20, 20]}), cvd=700), dict(bar(15, 107, 108, 106.5, 107.2, {107: [20, 20]}), cvd=600),
        dict(bar(16, 107, 107, 105.5, 106, {105: [70, 20], 106: [60, 30], 107: [10, 5]}), cvd=515)])]
    [s] = auction.run(bars, 1.0, 300, CFG, now=10**9)
    assert (s["side"], s["setup"]) == (1, "delta divergence at low") and s["stop"] == 91


def test_session_hours_stop_new_trades_and_close_open_ones():
    # bars start at 05:30 IST (t=0) and run every 5 minutes: bar 12 is 06:30-06:35
    breakout = bar(12, 103, 107, 103, 107, {103: [1, 5], 104: [2, 30], 105: [3, 60], 106: [2, 70], 107: [1, 40]})
    drift = [bar(13, 107, 108, 106, 107.5, {107: [1, 1]}), bar(14, 107.5, 108.5, 107, 108, {108: [1, 1]}), bar(15, 108, 109, 107, 108.5, {108: [1, 1]})]
    bars = BALANCE + [breakout] + drift
    [s] = auction.run(bars, 1.0, 300, CFG, now=10**9, session=("06:40", "06:45"))       # closed at the candle that ends 06:45
    assert (s["result"], s["r"]) == ("time exit", 0.2)
    assert auction.run(bars, 1.0, 300, CFG, now=10**9, session=("06:35", "06:45")) == []  # the entry candle ends 06:35: too late
    [s] = auction.run(bars, 1.0, 300, CFG, now=10**9)                                        # no session: still open at the end
    assert s["result"] == "open"


# trapped traders: a range with POC low in it (value 100..103, POC 101.5), range high 106
LOW = {100: [50, 50], 101: [60, 60], 102: [30, 30], 103: [20, 20], 104: [10, 10], 105: [10, 10], 106: [5, 5]}
LOW_BALANCE = [bar(i, 102, 106, 100, 102, LOW) for i in range(12)]
TRAP = bar(12, 105, 108, 105, 107, {105: [5, 20], 106: [5, 40], 107: [3, 45], 108: [2, 20]})   # buyers lift it above 106, close 107
BACK = bar(13, 107, 107, 105, 105.8, {107: [40, 20], 106: [150, 20], 105: [200, 30]})          # first close back under 106, sellers in control


def trap_run(extra, balance=LOW_BALANCE):
    return auction.run(balance + extra, 1.0, 300, CFG, now=10**9)


def test_trapped_buyers_above_the_range():
    [s] = trap_run([TRAP, BACK])
    assert (s["side"], s["setup"], s["entry"], s["stop"], s["target"]) == (-1, "trapped buyers above the range", 105.8, 109.0, 101.5)
    assert s["trap"] == {"level": 106, "extreme": 108, "delta_pct": 79, "share_pct": 75}


def test_not_trapped_without_aggressive_volume_beyond_the_level_or_without_the_return():
    thin = bar(12, 105, 108, 105, 107, {105: [40, 40], 106: [40, 40], 107: [3, 6], 108: [2, 3]})   # little buying above 106
    assert trap_run([thin, BACK]) == []
    held = bar(13, 107, 108, 106.5, 107.5, {107: [10, 30], 108: [5, 40]})                           # never came back
    assert trap_run([TRAP, held]) == []
    never_closed_out = bar(12, 105, 108, 105, 105.5, {105: [5, 20], 106: [5, 40], 107: [3, 45], 108: [2, 20]})   # spike, but closed inside
    assert trap_run([never_closed_out, BACK]) == []
    buyers_back = bar(13, 107, 107, 105, 105.8, {107: [20, 40], 106: [20, 150], 105: [30, 200]})   # the return is on buying, not selling
    assert trap_run([TRAP, buyers_back]) == []


def test_trapped_sellers_below_the_range_is_the_mirror_image():
    mirror = lambda x: dict(x, o=200 - x["o"], h=200 - x["l"], l=200 - x["h"], c=200 - x["c"], delta=-x["delta"],
                            levels={str(200 - float(p)): v[::-1] for p, v in x["levels"].items()})
    [s] = auction.run([mirror(b) for b in LOW_BALANCE + [TRAP, BACK]], 1.0, 300, CFG, now=10**9)
    assert (s["side"], s["setup"], s["entry"], s["stop"]) == (1, "trapped sellers below the range", 94.2, 91.0)


def test_a_reversal_can_come_on_the_candle_that_stops_the_old_trade():
    # bar 12 is a breakout BUY (stop 105.5); bar 13 trades through that stop AND is the first close back under the level: stop out, then SELL
    breakout = bar(12, 106.5, 108, 106.5, 108, {106: [20, 150], 107: [10, 200], 108: [5, 100]})
    out = trap_run([breakout, BACK])
    assert [(s["side"], s["result"]) for s in out] == [(1, "stop"), (-1, "open")]


def test_point_targets_are_marked_reached_or_stopped_first():
    from app.orderflow import auction
    bar = lambda t, h, l: {"t": t, "h": h, "l": l}
    buy = {"t": 0, "side": 1, "entry": 100.0, "stop": 90.0}
    # +30 reached on the second candle after the signal, T2 (+120) never
    bars = [bar(0, 101, 99), bar(300, 110, 95), bar(600, 131, 105), bar(900, 140, 120)]
    sigs = [dict(buy)]
    auction.mark_points(sigs, bars, 300, "NIFTY")
    assert sigs[0]["pt"]["t1"] == 130.0 and sigs[0]["pt"]["hit1"] and sigs[0]["pt"]["end"] == 600
    # BANKNIFTY has two targets; a candle that touches the stop and the target counts as stopped first
    bars = [bar(0, 101, 99), bar(300, 185, 89)]
    sigs = [dict(buy)]
    auction.mark_points(sigs, bars, 300, "BANKNIFTY")
    assert sigs[0]["pt"]["t1"] == 180.0 and sigs[0]["pt"]["t2"] == 220.0
    assert sigs[0]["pt"]["stopped"] and not sigs[0]["pt"]["hit1"]
    # SELL: targets below the entry
    sell = [{"t": 0, "side": -1, "entry": 100.0, "stop": 110.0}]
    auction.mark_points(sell, [bar(300, 105, 69)], 300, "NIFTY")
    assert sell[0]["pt"]["t1"] == 70.0 and sell[0]["pt"]["hit1"]


def test_natural_gas_is_recorded_and_has_a_row_size_and_session():
    from app import instruments, main, recorder
    assert "NATURALGAS" in recorder.UNDERLYINGS and "NATURALGAS" in instruments.INDICES
    assert main.ROWS["NATURALGAS"] > 0 and "NATURALGAS" in main.auction.SESSIONS
