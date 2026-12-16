"""Auction strategy: (1) value area from the day's volume profile, (2) where price is against it,
(3) orderflow at that edge (stacked imbalance, absorption, exhaustion), (4) resting orders (5-level depth).

Every signal uses only bars closed up to that moment. Outcomes are replayed on the bars that follow.
"""
from statistics import median

from .footprint import FootprintBar
from .signals import OFConfig

WARMUP_SEC = 3600        # no signals until the day has an hour of profile
EXHAUSTION_RATIO = 0.25  # extreme row holds under this share of an average row
DOMINANT_ROW = 0.40      # one imbalanced row holding this share of the bar's volume counts as a stack


def value_area(bars: list[FootprintBar], row: float) -> tuple[float, float, float]:
    """(val, poc_mid, vah); same 70% rule as the chart."""
    vol: dict[int, float] = {}
    for b in bars:
        for p, (s, a) in b.levels.items():
            k = round(p / row)
            vol[k] = vol.get(k, 0) + s + a
    poc = max(vol, key=vol.get)
    lo, hi, inside, total = poc, poc, vol[poc], sum(vol.values())
    first, last = min(vol), max(vol)
    while inside < total * 0.7 and (lo > first or hi < last):
        up = vol.get(hi + 1, 0) if hi < last else -1
        down = vol.get(lo - 1, 0) if lo > first else -1
        if up >= down:
            hi, inside = hi + 1, inside + up
        else:
            lo, inside = lo - 1, inside + down
    return lo * row, poc * row + row / 2, (hi + 1) * row


def _exhausted(b: FootprintBar, price: float) -> bool:
    """Hardly any trading at the bar's extreme: the side pushing there ran out."""
    if len(b.levels) < 4:
        return False
    return sum(b.levels.get(b.key(price), (0, 0))) <= EXHAUSTION_RATIO * b.volume / len(b.levels)


def _dominant_row(b: FootprintBar, prices: list, side: int, cfg: OFConfig) -> bool:
    """With wide rows a 5-minute candle has only 2-4 rows, so two imbalanced rows in a row can hardly happen.
    One imbalanced row that carries most of the candle's volume, with the delta clearly on the trade's side, is the same evidence."""
    if b.delta * side / b.volume < cfg.abs_delta_ratio:
        return False
    return any(sum(b.levels[p]) >= DOMINANT_ROW * b.volume for p in prices)


def evaluate_bar(prior: list[FootprintBar], b: FootprintBar, depth: float | None, cfg: OFConfig) -> dict | None:
    row = b.tick
    val, poc, vah = value_area(prior, row)
    rng = b.high - b.low
    if rng <= 0 or b.volume < 0.5 * median(x.volume for x in prior):
        return None
    # thresholds scale with the instrument: "big" means above the average quantity per side per row so far
    qty = [q for x in prior for lv in x.levels.values() for q in lv]
    buys, sells = b.imbalances(cfg.imb_ratio, sum(qty) / len(qty))
    prev, pos, dr = prior[-1].close, (b.close - b.low) / rng, b.delta / b.volume

    for side in (1, -1):
        if depth is not None and (depth - 1) * side < 0:  # more orders resting against the trade
            continue
        near, far = (b.low, b.high) if side > 0 else (b.high, b.low)
        edge_out, edge_in = (vah, val) if side > 0 else (val, vah)
        stop = near - side * row if side > 0 else near + row * 2  # one row beyond the signal bar
        risk = (b.close - stop) * side
        imbalance = b.stacked(buys if side > 0 else sells, cfg.stack) or _dominant_row(b, buys if side > 0 else sells, side, cfg)
        closes_strong = pos >= 1 - cfg.abs_close_pct if side > 0 else pos <= cfg.abs_close_pct

        setup = target = None
        # A. initiative: price leaves value with aggressive orders behind it
        if (prev - edge_out) * side <= 0 < (b.close - edge_out) * side and b.delta * side > 0 and imbalance:
            setup, target = "breakout from value", b.close + side * 2 * risk
        # B. responsive: price tests the far edge of value and is turned back
        elif (near - edge_in) * side <= 0 < (b.close - edge_in) * side:
            absorbed = dr * side <= -cfg.abs_delta_ratio and closes_strong
            exhausted = _exhausted(b, near) and b.delta * side > 0 and (pos - 0.5) * side > 0
            if (absorbed or exhausted) and (poc - b.close) * side >= risk:
                setup, target = ("absorption at value edge" if absorbed else "exhaustion at value edge"), poc
        if setup:
            return {"t": b.start, "side": side, "setup": setup, "entry": b.close, "stop": round(stop, 2), "target": round(target, 2),
                    "val": val, "poc": poc, "vah": vah, "delta": b.delta, "depth": depth}
    return None


def run(dicts: list[dict], row: float, tf: int, cfg: OFConfig, now: float) -> list[dict]:
    """dicts: footprint bars of one session (to_dict() plus optional 'depth'). One trade at a time."""
    bars = [FootprintBar(d["t"], row, d["o"], d["h"], d["l"], d["c"], {float(p): v for p, v in d["levels"].items()},
                         d["delta"], d["volume"]) for d in dicts]
    out, open_ = [], None
    for i, b in enumerate(bars):
        if open_:
            s, risk = open_["side"], abs(open_["entry"] - open_["stop"])
            hit_stop = (b.low <= open_["stop"]) if s > 0 else (b.high >= open_["stop"])
            hit_target = (b.high >= open_["target"]) if s > 0 else (b.low <= open_["target"])
            if hit_stop:  # if one bar touches both, assume the stop came first
                open_.update(result="stop", r=-1.0)
                open_ = None
            elif hit_target:
                open_.update(result="target", r=round(abs(open_["target"] - open_["entry"]) / risk, 2))
                open_ = None
            else:
                open_["r"] = round((b.close - open_["entry"]) * s / risk, 2)
            continue
        if b.start + tf > now or b.start - bars[0].start < WARMUP_SEC:
            continue
        sig = evaluate_bar(bars[:i], b, dicts[i].get("depth"), cfg)
        if sig:
            open_ = {**sig, "result": "open", "r": 0.0}
            out.append(open_)
    return out
