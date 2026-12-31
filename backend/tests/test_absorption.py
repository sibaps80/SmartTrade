from app.orderflow import absorption as ab


def bar(t, o, h, l, c, buy, sell, unknown=0.0):
    v = buy + sell + unknown
    return {"t": t, "o": o, "h": h, "l": l, "c": c, "buy_vol": buy, "sell_vol": sell, "volume": v, "coverage": (buy + sell) / v}


def history(n=30):
    """Ordinary bars: sellers move price, in proportion to their volume."""
    out = []
    for i in range(n):
        sell = 100 + (i % 5) * 10
        move = sell / 10
        out.append(bar(i * 300, 100, 100.5, 100 - move, 100 - move + 0.5, 90, sell))
    return out


def test_sellers_absorbed_scores_high_for_long_only():
    prior = history()
    absorbed = bar(9000, 100, 100.4, 95, 100.3, 100, 400)    # 4x the usual selling, price ends above the open
    r = ab.score(prior, absorbed, 1, 1.0)
    assert r["score"] > 0.85 and r["efficiency"] == 0
    assert r["components"]["volume"] == 1.0 and r["components"]["inefficiency"] == 1.0
    mirror = ab.score(prior, absorbed, -1, 1.0)               # buyers were not the aggressor
    assert mirror is None or mirror["score"] < r["score"]


def test_efficient_selling_scores_low():
    prior = history()
    trending = bar(9000, 100, 100.2, 55, 55.5, 50, 400)       # big selling that moved price more per lot than usual
    assert ab.score(prior, trending, 1, 1.0)["score"] < 0.5


def test_buyers_absorbed_is_the_mirror_image():
    prior = [dict(b, o=200 - (b["o"] - 100), h=200 - (b["l"] - 100), l=200 - (b["h"] - 100), c=200 - (b["c"] - 100),
                  buy_vol=b["sell_vol"], sell_vol=b["buy_vol"]) for b in history()]
    absorbed = bar(9000, 100, 105, 99.6, 99.7, 400, 100)
    assert ab.score(prior, absorbed, -1, 1.0)["score"] > 0.85


def test_not_enough_history_or_no_aggression_gives_none():
    assert ab.score(history(5), bar(1, 100, 101, 99, 100, 100, 100), 1, 1.0) is None
    assert ab.score(history(), bar(1, 100, 101, 99, 100, 100, 0), 1, 1.0) is None     # no selling at all
    assert ab.score(history(), bar(1, 100, 100, 100, 100, 100, 100), 1, 1.0) is None  # no range


def test_unknown_volume_is_not_aggression_and_coverage_is_passed_on():
    prior = history()
    b = bar(9000, 100, 100.4, 95, 100.3, 100, 400, unknown=500)
    r = ab.score(prior, b, 1, 1.0)
    assert r["coverage"] == 0.5
    assert r["components"]["dominance"] == 0.8      # 400 of the 500 classified lots, unknown ignored


def test_uses_only_earlier_bars_and_is_deterministic():
    bars = history(40) + [bar(99999, 100, 100.4, 95, 100.3, 100, 400)]
    first = ab.score_series(bars, 1.0)
    assert first == ab.score_series(bars, 1.0)
    # appending a later bar never changes an earlier score
    longer = ab.score_series(bars + [bar(100300, 100, 101, 99, 100, 90, 90)], 1.0)
    assert longer[:len(first)] == first
    assert first[10]["long"] is None and first[-1]["long"]["score"] > 0.85
