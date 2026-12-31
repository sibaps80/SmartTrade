from app.orderflow import delta as dl


def bar(t, lo, hi, close, delta, vol=100, **kw):
    return {"t": t, "o": (lo + hi) / 2, "h": hi, "l": lo, "c": close, "delta": delta, "volume": vol, **kw}


def selling_run():
    """Six bars: heavy selling that pushes price down, the last one with the selling fading."""
    return [bar(0, 98, 100, 98.5, -40), bar(1, 96, 98.5, 96.5, -50), bar(2, 94, 96.5, 94.5, -45),
            bar(3, 92, 94.5, 92.5, -40), bar(4, 90, 92.5, 90.5, -35), bar(5, 89.5, 91, 90.5, -15)]


def test_all_three_stages_for_a_bullish_reversal():
    r = dl.reversal(selling_run(), bar(6, 90, 93, 92.5, 40), 1)
    assert r["stage"] == 3 and r["peak_pressure"] == 0.5 and r["last_pressure"] == 0.15 and r["accel"] == 0.55
    assert r["extreme"] == 89.5


def test_stage_stops_where_the_evidence_stops():
    prior = selling_run()
    assert dl.reversal(prior, bar(6, 90, 93, 92.5, 5), 1)["stage"] == 1      # exhaustion, but no delta flip
    assert dl.reversal(prior, bar(6, 90, 93, 90.8, 40), 1)["stage"] == 2     # flipped, but not above the previous high (91)
    still = prior[:-1] + [bar(5, 88, 90.5, 88.5, -45)]                       # selling has not faded
    assert dl.reversal(still, bar(6, 88, 93, 92.5, 40), 1)["stage"] == 0


def test_no_prior_aggression_or_old_extreme_is_not_exhaustion():
    calm = [bar(i, 100, 101, 100.5, -5) for i in range(6)]                   # 5% delta share: never real aggression
    assert dl.reversal(calm, bar(6, 100, 103, 102.5, 40), 1)["stage"] == 0
    old = selling_run()
    old[0:1] = [bar(0, 80, 100, 98.5, -40)]                                  # the low was set 6 bars ago, not recently
    assert dl.reversal(old, bar(6, 90, 93, 92.5, 40), 1)["stage"] == 0


def test_bearish_is_the_mirror_image():
    prior = [dict(b, h=200 - b["l"], l=200 - b["h"], c=200 - b["c"], delta=-b["delta"]) for b in selling_run()]
    assert dl.reversal(prior, bar(6, 107, 110, 107.5, -40), -1)["stage"] == 3
    assert dl.reversal(prior, bar(6, 107, 110, 107.5, -40), 1)["stage"] == 0


def test_too_little_history_gives_none_and_acceleration():
    assert dl.reversal(selling_run()[:5], bar(6, 90, 93, 92.5, 40), 1) is None
    assert dl.acceleration([], bar(0, 1, 2, 1, 0)) is None
    assert dl.acceleration([bar(0, 1, 2, 1, -20)], bar(1, 1, 2, 1, 30)) == 0.5


def test_cvd_flavours_are_passed_through_unmixed_and_series_is_causal():
    cur = bar(6, 90, 93, 92.5, 40, cvd=10, rcvd=-5, cvd_verified=3, verified_delta=12, estimated_delta=28, coverage=95.0)
    r = dl.reversal(selling_run(), cur, 1)
    assert (r["cvd"], r["rcvd"], r["cvd_verified"], r["verified_delta"], r["estimated_delta"]) == (10, -5, 3, 12, 28)
    bars = selling_run() + [cur]
    first = dl.reversal_series(bars)
    assert first[6]["long"]["stage"] == 3 and first[2]["long"] is None
    assert dl.reversal_series(bars + [bar(7, 90, 95, 94, 10)])[:7] == first
