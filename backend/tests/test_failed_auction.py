from app.orderflow import failed_auction as fa


def bar(t, o, h, l, c, delta=0, vol=100, levels=None):
    return {"t": t, "o": o, "h": h, "l": l, "c": c, "delta": delta, "volume": vol, "levels": levels or {}}


def rng():
    """12 bars between 100 and 110."""
    return [bar(i, 104, 110 if i == 5 else 108, 100 if i == 7 else 102, 105) for i in range(12)]


def test_upside_break_then_close_back_inside_with_all_evidence():
    prior = rng() + [bar(12, 108, 113, 108, 112, 30, 100, {"111": [5, 45], "112": [5, 25]})]     # breaks 110, 70% of the volume above it
    r = fa.failure(prior, bar(13, 111, 111.5, 106, 107, -30), -1)
    assert r["side"] == -1 and r["level"] == 110 and r["break_t"] == 12 and r["bars_out"] == 1 and r["stop_at"] == 113
    assert r["trapped"] and r["delta"] and r["closes"] and not r["rejected"] and r["score"] == 3
    assert r["trapped_share"] == 0.7 and r["delta_share"] == 0.3


def test_one_bar_failure_is_a_break_and_a_return_with_a_wick():
    r = fa.failure(rng(), bar(12, 108, 113, 107, 108, -20), -1)
    assert r["bars_out"] == 0 and r["rejected"] and r["delta"] and r["closes"]


def test_still_outside_or_no_break_gives_none():
    prior = rng() + [bar(12, 108, 113, 108, 112)]
    assert fa.failure(prior, bar(13, 112, 115, 111, 114), -1) is None           # still above the range
    assert fa.failure(rng(), bar(12, 105, 109, 104, 106), -1) is None           # never broke it


def test_only_the_first_bar_back_inside_is_scored():
    prior = rng() + [bar(12, 108, 113, 108, 112), bar(13, 112, 112, 106, 107)]   # bar 13 already came back
    assert fa.failure(prior, bar(14, 107, 108, 105, 106), -1) is None


def test_old_break_is_not_remembered():
    prior = rng() + [bar(12, 108, 113, 108, 112)] + [bar(13 + i, 112, 113, 111, 112) for i in range(4)]
    assert fa.failure(prior, bar(17, 112, 112, 106, 107), -1) is None            # break was 5 bars ago (> WAIT)


def test_downside_is_the_mirror_image():
    flip = lambda b: dict(b, o=210 - b["o"], h=210 - b["l"], l=210 - b["h"], c=210 - b["c"], delta=-b["delta"],
                          levels={str(210 - float(p)): [v[1], v[0]] for p, v in b["levels"].items()})
    prior = [flip(x) for x in rng() + [bar(12, 108, 113, 108, 112, 30, 100, {"111": [5, 45], "112": [5, 25]})]]
    r = fa.failure(prior, flip(bar(13, 111, 111.5, 106, 107, -30)), 1)
    assert r["side"] == 1 and r["level"] == 100 and r["score"] == 3 and r["stop_at"] == 97
    assert fa.failure(prior, flip(bar(13, 111, 111.5, 106, 107, -30)), -1) is None


def test_series_is_causal():
    bars = rng() + [bar(12, 108, 113, 108, 112, 30, 100, {"111": [5, 45], "112": [5, 25]}), bar(13, 111, 111.5, 106, 107, -30)]
    first = fa.failure_series(bars)
    assert first[13]["short"]["score"] == 3 and first[3]["short"] is None
    assert fa.failure_series(bars + [bar(14, 107, 108, 104, 105)])[:14] == first
