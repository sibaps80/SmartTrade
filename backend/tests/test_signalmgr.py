from app import signalmgr as sm


def sig(t, side=1, setup="absorption at value edge"):
    return {"t": t, "side": side, "setup": setup, "result": "open"}


def test_setups_map_to_strategy_families():
    names = {"breakout from value": "breakout", "continuation (above value)": "continuation", "absorption at value edge": "absorption",
             "exhaustion at value edge": "absorption", "delta divergence at high": "delta_reversal",
             "trapped buyers above the range": "failed_auction", "something new": "other"}
    assert {k: sm.strategy_of(k) for k in names} == names


def test_id_is_deterministic_and_distinguishes_side_and_strategy():
    a = sig(1000)
    assert sm.signal_id("13", a) == sm.signal_id("13", dict(a)) == "13-1000-B-absorption"
    assert sm.signal_id("13", sig(1000, -1)) != sm.signal_id("13", a)
    assert sm.signal_id("13", sig(1000, setup="breakout from value")) != sm.signal_id("13", a)
    assert sm.signal_id("14", a) != sm.signal_id("13", a)


def test_repeated_scans_announce_a_signal_once():
    book = sm.SignalBook()
    first = book.update("13", [sig(1000)], [], now=1)
    assert first == [("confirmed", "13-1000-B-absorption")]
    assert book.update("13", [sig(1000)], [], now=31) == []          # the next 30 s scan sees the same signal
    assert book.update("13", [sig(1000), sig(1300, -1)], [], now=61) == [("confirmed", "13-1300-S-absorption")]


def test_signals_are_tagged_in_place():
    x = sig(1000)
    sm.SignalBook().update("13", [x], [], 1)
    assert (x["id"], x["strategy"], x["status"]) == ("13-1000-B-absorption", "absorption", "confirmed") and "blocked" not in x


def test_provisional_then_confirmed_or_withdrawn():
    book = sm.SignalBook()
    assert book.update("13", [], [sig(1000)], 1) == [("new_provisional", "13-1000-B-absorption")]
    assert book.update("13", [], [sig(1000)], 6) == []                 # still forming, still the same
    assert book.update("13", [sig(1000)], [], 12) == [("confirmed", "13-1000-B-absorption")]
    assert book.update("13", [sig(1000)], [], 42) == []
    book.update("13", [], [sig(1300, -1)], 100)
    assert book.update("13", [], [], 400) == [("withdrawn", "13-1300-S-absorption")]   # the candle closed without that signal
    assert book.update("13", [], [], 430) == []


def test_withdrawal_is_per_security():
    book = sm.SignalBook()
    book.update("13", [], [sig(1000)], 1)
    assert book.update("25", [], [], 2) == []
    assert book.update("13", [], [], 3) == [("withdrawn", "13-1000-B-absorption")]


def test_provisional_runner_only_sees_the_forming_candle():
    bars = [{"t": 0}, {"t": 300}]
    seen = []
    runner = lambda now: seen.append(now) or [sig(0), sig(300)]
    assert [x["t"] for x in sm.provisional(bars, 300, now=450, runner=runner)] == [300] and seen == [601]
    assert sm.provisional(bars, 300, now=600, runner=runner) == [] and sm.provisional([], 300, 0, runner) == []   # last candle already closed


def test_gate_blocks_once_and_keeps_the_decision():
    reasons = iter(["market feed stale", None])
    book = sm.SignalBook()
    x = sig(1000)
    book.update("13", [x], [], 1, gate=lambda s: next(reasons))
    assert x["blocked"] == "market feed stale"
    y = sig(1000)
    book.update("13", [y], [], 31, gate=lambda s: next(reasons))      # data recovered, but the decision was made at confirmation
    assert y["blocked"] == "market feed stale"


def test_block_reason():
    assert sm.block_reason(True, 100) == "market feed stale"
    assert "60%" in sm.block_reason(False, 60.0, 90)
    assert sm.block_reason(False, 95.0, 90) is None and sm.block_reason(False, None, 90) is None
