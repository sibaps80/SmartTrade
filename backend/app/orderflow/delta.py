"""Delta reversal measurement for closed footprint bars (nothing here opens or closes a trade).

side +1 = a bullish reversal after aggressive SELLING ran out; side -1 = a bearish reversal after aggressive BUYING ran out.
`pressure` is a bar's delta share (delta / volume) signed so that positive means the aggressor being exhausted: for side +1 selling.

Three stages, each needs the one before it:
  1 exhaustion  there was real aggression (peak pressure >= EXH_MIN in the last LOOKBACK bars), price put its extreme in the last
                EXTREME_WAIT bars, and the latest prior bar's pressure has faded to EXH_FADE of the peak (or below)
  2 delta flip  the scored bar's delta is at least FLIP of its volume on the reversal side
  3 price       the scored bar closes beyond the far end of the bar before it

Delta acceleration is the change in delta share from the bar before to this one (second difference of delta).
Session CVD, rolling CVD and the verified part of the session CVD are passed through side by side, never mixed: verified CVD only
contains volume whose side came from the quote on a trade-level row, everything else in CVD is estimated.
Bars are FootprintBar.to_dict() dicts, oldest first; only bars before the scored one are used for context.
"""
from __future__ import annotations

LOOKBACK = 6
EXTREME_WAIT = 3
EXH_MIN = 0.15
EXH_FADE = 0.5
FLIP = 0.10


def share(b: dict) -> float:
    return b["delta"] / b["volume"] if b["volume"] else 0.0


def acceleration(prior: list[dict], b: dict) -> float | None:
    """Change in delta share against the previous bar: positive = buying getting stronger (or selling weaker)."""
    return share(b) - share(prior[-1]) if prior else None


def reversal(prior: list[dict], b: dict, side: int) -> dict | None:
    """Stage reached (0-3) and the evidence, or None with too little history."""
    if len(prior) < LOOKBACK:
        return None
    win = prior[-LOOKBACK:]
    press = [-side * share(x) for x in win]
    peak = max(press)
    ext = (lambda x: x["l"]) if side > 0 else (lambda x: -x["h"])
    best = min(range(len(win)), key=lambda i: (ext(win[i]), -i))     # the latest bar holding the extreme
    extreme_recent = len(win) - 1 - best < EXTREME_WAIT
    fading = peak > 0 and press[-1] <= EXH_FADE * peak
    s1 = peak >= EXH_MIN and extreme_recent and fading
    s2 = s1 and side * share(b) >= FLIP
    far = prior[-1]["h"] if side > 0 else prior[-1]["l"]
    s3 = s2 and (b["c"] - far) * side > 0
    return {
        "stage": s1 + s2 + s3, "side": side, "peak_pressure": round(peak, 4), "last_pressure": round(press[-1], 4),
        "accel": round(share(b) - share(prior[-1]), 4), "extreme": win[best]["l"] if side > 0 else win[best]["h"],
        "cvd": b.get("cvd"), "rcvd": b.get("rcvd"), "cvd_verified": b.get("cvd_verified"), "verified_delta": b.get("verified_delta"),
        "estimated_delta": b.get("estimated_delta"), "coverage": b.get("coverage"),
    }


def reversal_series(bars: list[dict]) -> list[dict]:
    """Both sides for every bar: {"t", "long": result-or-None, "short": result-or-None}."""
    return [{"t": b["t"], "long": reversal(bars[:i], b, 1), "short": reversal(bars[:i], b, -1)} for i, b in enumerate(bars)]
