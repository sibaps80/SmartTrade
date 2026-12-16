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
