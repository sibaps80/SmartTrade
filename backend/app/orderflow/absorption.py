"""Absorption scoring for closed footprint bars (measurement only: nothing here opens or closes a trade).

Absorption = aggressive volume that fails to move price. For side +1 sellers are absorbed (a long setup), for -1 buyers are.
Every component is normalised against the same instrument's own recent bars, so no threshold is a fixed number of lots or points:

  volume       percentile of the aggressor volume against the last HISTORY bars
  inefficiency 1 - percentile of (net move in the aggressor's direction in rows / aggressor volume)
  recovery     where the bar closed inside its range, away from the aggressor's extreme
  dominance    aggressor share of the classified (buy + sell) volume

Percentiles use only bars before the one being scored, so a replay gives the same score the live scan gave.
Bars are the dicts of FootprintBar.to_dict(); unknown volume is never counted as aggression, and `coverage` is passed through
so a caller can discount bars whose direction was mostly guessed.
"""
from __future__ import annotations

HISTORY = 100        # prior bars that make the percentile reference
MIN_HISTORY = 20     # fewer than this and the score is None rather than a guess
WEIGHTS = {"volume": 0.30, "inefficiency": 0.30, "recovery": 0.20, "dominance": 0.20}   # starting point, not tuned


def _aggressor(b: dict, side: int) -> float:
    return b.get("sell_vol", 0.0) if side > 0 else b.get("buy_vol", 0.0)


def _efficiency(b: dict, side: int, row: float) -> float | None:
    """Rows of net price move in the aggressor's direction per unit of aggressor volume (0 when price went the other way)."""
    agg = _aggressor(b, side)
    if agg <= 0 or row <= 0:
        return None
    return max(0.0, (b["o"] - b["c"]) * side) / row / agg


def _percentile(x: float, ref: list[float]) -> float:
    below = sum(1 for r in ref if r < x)
    ties = sum(1 for r in ref if r == x)
    return (below + ties / 2) / len(ref)


def score(prior: list[dict], b: dict, side: int, row: float) -> dict | None:
    """Absorption score in [0, 1] for `b` against `prior`, or None when there is too little history or no aggression to measure."""
    ref = prior[-HISTORY:]
    eff = _efficiency(b, side, row)
    rng = b["h"] - b["l"]
    known = b.get("buy_vol", 0.0) + b.get("sell_vol", 0.0)
    if eff is None or rng <= 0 or known <= 0:
        return None
    vols = [v for v in (_aggressor(x, side) for x in ref) if v > 0]
    effs = [e for e in (_efficiency(x, side, row) for x in ref) if e is not None]
    if len(vols) < MIN_HISTORY or len(effs) < MIN_HISTORY:
        return None
    c = {
        "volume": _percentile(_aggressor(b, side), vols),
        "inefficiency": 1 - _percentile(eff, effs),
        "recovery": (b["c"] - b["l"]) / rng if side > 0 else (b["h"] - b["c"]) / rng,
        "dominance": _aggressor(b, side) / known,
    }
    return {"score": round(sum(WEIGHTS[k] * c[k] for k in WEIGHTS), 4), "components": {k: round(v, 4) for k, v in c.items()},
            "efficiency": eff, "coverage": b.get("coverage", 1.0)}


def score_series(bars: list[dict], row: float) -> list[dict]:
    """Both sides for every bar, oldest first. Each entry: {"t", "long": score-or-None, "short": score-or-None}."""
    return [{"t": b["t"], "long": score(bars[:i], b, 1, row), "short": score(bars[:i], b, -1, row)} for i, b in enumerate(bars)]
