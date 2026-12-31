"""Failed auction measurement for closed footprint bars (nothing here opens or closes a trade).

side -1 = a failed UPSIDE auction (price broke above the recent range, found no acceptance, came back in): the move after it is down.
side +1 = the inverse, a failed downside auction. Every condition below is written once for -1 and mirrored with `side`.

For the scored bar b (the bar that has closed back inside) look at the last WAIT bars and b itself for the break bar k:
  level   the extreme of the RANGE bars before k (the range being broken)
  broke   bar k traded beyond the level
  return  b closes back inside the level, and every bar between k and b closed beyond it (b is the first bar back in)
Evidence, each yes/no:
  rejected  the break bar left a wick of at least WICK of its range beyond its body (price was pushed back on the same bar)
  trapped   at least TRAPPED of the break bar's volume traded beyond the level on the breakout side (aggressors who are now offside)
  delta     b's delta is at least DELTA of its volume against the break (opposite-side delta has developed)
  closes    b closes in the half of its range away from the break
`score` counts the four. `stop_at` is the extreme of the failed excursion, where a trade against the break would be wrong.
Bars are FootprintBar.to_dict() dicts, oldest first; the levels dict is {"price": [sell, buy]}.
"""
from __future__ import annotations

RANGE = 12
WAIT = 3
WICK = 0.30
TRAPPED = 0.25
DELTA = 0.10


def _beyond(px: float, level: float, side: int) -> bool:
    return (px - level) * -side > 0


def failure(prior: list[dict], b: dict, side: int) -> dict | None:
    """The failed-auction evidence for scored bar b, or None when b is not the first bar back inside a recent break."""
    seq = prior + [b]
    n = len(seq) - 1
    for k in range(max(RANGE, n - WAIT), n + 1):          # oldest candidate break first; k == n is a break and a return on one bar
        rng = seq[k - RANGE:k]
        level = max(x["h"] for x in rng) if side < 0 else min(x["l"] for x in rng)
        t = seq[k]
        if not _beyond(t["h"] if side < 0 else t["l"], level, side):
            continue
        if _beyond(b["c"], level, side):                   # b has not come back in
            continue
        if not all(_beyond(x["c"], level, side) for x in seq[k:n]):   # every bar from the break to just before b stayed out (none when k == n)
            continue
        extreme = max(x["h"] for x in seq[k:]) if side < 0 else min(x["l"] for x in seq[k:])
        rangebar = t["h"] - t["l"]
        body_edge = max(t["o"], t["c"]) if side < 0 else min(t["o"], t["c"])
        wick = ((t["h"] - body_edge) if side < 0 else (body_edge - t["l"])) / rangebar if rangebar else 0.0
        beyond_vol = sum(lv[1] if side < 0 else lv[0] for p, lv in t["levels"].items()
                         if (float(p) >= level if side < 0 else float(p) <= level))
        trapped = beyond_vol / t["volume"] if t["volume"] else 0.0
        dshare = side * b["delta"] / b["volume"] if b["volume"] else 0.0
        brange = b["h"] - b["l"]
        pos = (b["c"] - b["l"]) / brange if brange else 0.5
        ev = {"rejected": wick >= WICK, "trapped": trapped >= TRAPPED, "delta": dshare >= DELTA, "closes": (pos < 0.5) if side < 0 else (pos > 0.5)}
        return {"side": side, "level": level, "break_t": t["t"], "bars_out": n - k, "stop_at": extreme, "score": sum(ev.values()), **ev,
                "wick": round(wick, 4), "trapped_share": round(trapped, 4), "delta_share": round(dshare, 4)}
    return None


def failure_series(bars: list[dict]) -> list[dict]:
    """Both sides for every bar: {"t", "long": result-or-None, "short": result-or-None}. long = failed downside auction."""
    return [{"t": b["t"], "long": failure(bars[:i], b, 1), "short": failure(bars[:i], b, -1)} for i, b in enumerate(bars)]
