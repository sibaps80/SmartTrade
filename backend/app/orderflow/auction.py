"""Auction strategy: (1) value area from the day's volume profile, (2) where price is against it,
(3) orderflow at that edge (stacked imbalance, absorption, exhaustion), (4) resting orders (5-level depth).

Every signal uses only bars closed up to that moment. Outcomes are replayed on the bars that follow.
"""
import time
from statistics import median

from .footprint import FootprintBar
from .signals import OFConfig

# (no new trade from, close everything at), IST. Same hours the paper engine uses.
SESSIONS = {"NIFTY": ("15:00", "15:15"), "BANKNIFTY": ("15:00", "15:15"), "SENSEX": ("15:00", "15:15"), "CRUDEOIL": ("23:00", "23:15"), "NATURALGAS": ("23:00", "23:15")}

WARMUP_SEC = 3600        # no signals until the day has an hour of profile
OPENS = {"NIFTY": "09:15", "BANKNIFTY": "09:15", "SENSEX": "09:15", "CRUDEOIL": "09:00", "NATURALGAS": "09:00"}  # IST; the warm-up hour counts from here, so a late-starting recorder does not push it back
CONT_LOOKBACK = 6        # continuation: the candle closes beyond the extreme of the 6 candles before it...
CONT_DELTA = 0.20        # ...with delta of at least this share of its volume on the trade's side
CONT_VOLUME = 0.8        # ...and at least this share of the median candle volume
TRAIL_MARKETS = {"CRUDEOIL", "NATURALGAS"}   # replay of 15-30 Dec: trailing paid more than a fixed 2R on MCX, less on Nifty / Bank Nifty (trends ran to the close)
TRAIL_AFTER = 1.0        # a trailing continuation trade has no fixed target: once it is this many R in profit the stop trails...
TRAIL_BARS = 3           # ...one row beyond the last 3 candles (it only ever tightens)
WARN_FLOW = 0.20         # warning: two candles in a row with delta this share of volume against the trade
EXHAUSTION_RATIO = 0.25  # extreme row holds under this share of an average row
DIVERGENCE_WINDOW = 8     # the new extreme is one of the last 8 closed candles
DIVERGENCE_LOOKBACK = 24  # ...and is compared with the extreme before it, up to 24 candles back
DIVERGENCE_WAIT = 3       # the signal candle comes within 3 candles of the new extreme
TRAP_RANGE = 12          # the level a trap breaks is the extreme of the 12 candles before the trap candle
TRAP_WAIT = 3           # the trap candle is one of the last 3 closed candles
TRAP_DELTA = 0.15       # |delta| of the trap candle, share of its volume, on the breakout side
TRAP_SHARE = 0.25       # aggressor volume traded beyond the level, share of the trap candle's volume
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


def _divergence(prior: list[FootprintBar], b: FootprintBar, depth: float | None, val: float, poc: float, vah: float) -> dict | None:
    """Price makes a new extreme at the edge of value while cumulative delta does not (CVD lower high / higher low):
    the push has no aggressive buying (selling) behind it. It is a signal when the next candle closes back beyond the
    extreme candle's far end with delta on the trade's side. Stop beyond the extreme, target the POC."""
    row, n = b.tick, len(prior)
    for side in (-1, 1):  # side = the trade: -1 SELL after a higher high on lower CVD; +1 BUY after a lower low on higher CVD
        if depth is not None and (depth - 1) * side < 0:
            continue
        ext = (lambda x: x.high) if side < 0 else (lambda x: -x.low)
        win = prior[-DIVERGENCE_WINDOW:]
        h_i = n - len(win) + max(range(len(win)), key=lambda i: (ext(win[i]), i))
        h, earlier = prior[h_i], prior[max(0, h_i - DIVERGENCE_LOOKBACK):max(0, h_i - 2)]
        if not earlier or not 1 <= n - h_i <= DIVERGENCE_WAIT:
            continue
        e = max(earlier, key=lambda x: (ext(x), x.start))
        at_edge = h.high >= vah - row if side < 0 else h.low <= val + row
        diverges = ext(h) >= ext(e) and (h.cvd - e.cvd) * side > 0
        far, beyond = (h.low, h.high) if side < 0 else (h.high, h.low)
        turned = (prior[-1].close - far) * side <= 0 and (b.close - far) * side > 0 and b.delta * side > 0  # first close beyond it, sellers (buyers) in control
        stop = beyond - side * row
        risk = (stop - b.close) * -side
        if not (at_edge and diverges and turned) or risk <= 0 or (b.close - poc) * -side < risk:
            continue
        return {"t": b.start, "side": side, "setup": "delta divergence at " + ("high" if side < 0 else "low"), "entry": b.close,
                "stop": round(stop, 2), "target": round(poc, 2), "val": val, "poc": poc, "vah": vah, "delta": b.delta, "depth": depth,
                "divergence": {"extreme": beyond, "cvd": h.cvd, "prev_extreme": e.high if side < 0 else e.low, "prev_cvd": e.cvd}}
    return None


def _trapped(prior: list[FootprintBar], b: FootprintBar, depth: float | None, val: float, poc: float, vah: float) -> dict | None:
    """Trapped traders: price breaks out of its recent range and closes beyond it on aggressive volume traded beyond the level,
    then a later candle closes back inside the range. Those aggressors are now offside and their exits push price the other way.
    Trade against them: stop beyond the trap extreme, target the POC."""
    row, n = b.tick, len(prior)
    for side in (-1, 1):  # side = the trade: -1 SELL (buyers trapped above the range), +1 BUY (sellers trapped below it)
        if depth is not None and (depth - 1) * side < 0:
            continue
        for i in range(max(TRAP_RANGE, n - TRAP_WAIT), n):
            t, rng = prior[i], prior[i - TRAP_RANGE:i]
            level = max(x.high for x in rng) if side < 0 else min(x.low for x in rng)
            beyond = lambda px: (px - level) * -side > 0    # on the breakout side of the level
            if not t.volume or not all(beyond(x.close) for x in prior[i:]) or (b.close - level) * -side >= 0 or b.delta * side <= 0:
                continue
            first = t.key(level)
            aggressor = sum(lv[1] if side < 0 else lv[0] for p, lv in t.levels.items() if (p >= first if side < 0 else p <= first))
            delta_pct = t.delta * -side / t.volume
            if delta_pct < TRAP_DELTA or aggressor / t.volume < TRAP_SHARE:
                continue
            extreme = max(x.high for x in prior[i:] + [b]) if side < 0 else min(x.low for x in prior[i:] + [b])
            stop = extreme - side * row
            risk = (stop - b.close) * -side
            if risk <= 0 or (b.close - poc) * -side < risk:
                continue
            return {"t": b.start, "side": side, "setup": "trapped " + ("buyers above the range" if side < 0 else "sellers below the range"),
                    "entry": b.close, "stop": round(stop, 2), "target": round(poc, 2), "val": val, "poc": poc, "vah": vah,
                    "delta": b.delta, "depth": depth,
                    "trap": {"level": level, "extreme": extreme, "delta_pct": round(delta_pct * 100), "share_pct": round(aggressor / t.volume * 100)}}
    return None


def _continuation(prior: list[FootprintBar], b: FootprintBar, depth: float | None, val: float, poc: float, vah: float, med: float) -> dict | None:
    """One-sided move: the candle closes outside value at a new 6-candle extreme, with aggressive delta, volume and a 6-candle CVD trend
    all on the trade's side. The other setups wait for a first close outside value or a turn; this one joins a move already running.
    Stop beyond the last 3 candles, target 2R."""
    row, n = b.tick, len(prior)
    if n < CONT_LOOKBACK + 1 or not b.volume or b.volume < CONT_VOLUME * med:
        return None
    last = prior[-CONT_LOOKBACK:]
    for side in (-1, 1):  # side = the trade: -1 SELL a move down below value, +1 BUY a move up above it. The resting-order (depth) filter is not used: in a trend the book always leans against it
        outside = b.close < val if side < 0 else b.close > vah
        new_extreme = b.close < min(x.low for x in last) if side < 0 else b.close > max(x.high for x in last)
        if not (outside and new_extreme) or b.delta * side < CONT_DELTA * b.volume or (b.cvd - prior[-CONT_LOOKBACK].cvd) * side <= 0:
            continue
        recent = prior[-2:] + [b]
        stop = max(x.high for x in recent) + row if side < 0 else min(x.low for x in recent) - row
        risk = (stop - b.close) * -side
        if risk <= 0:
            continue
        return {"t": b.start, "side": side, "setup": "continuation: new " + ("low" if side < 0 else "high") + " outside value", "entry": b.close,
                "stop": round(stop, 2), "target": round(b.close + side * 2 * risk, 2), "val": val, "poc": poc, "vah": vah, "delta": b.delta, "depth": depth}
    return None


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
    return _divergence(prior, b, depth, val, poc, vah) or _trapped(prior, b, depth, val, poc, vah) or _continuation(prior, b, depth, val, poc, vah, median(x.volume for x in prior))


def _selected(sig: dict, last3: list[FootprintBar], cfg: OFConfig) -> bool:
    """Optional stricter selection (both off by default): drop the reversal setups, and require 3-candle delta momentum on the trade's side."""
    if not cfg.reversal_setups and not sig["setup"].startswith(("breakout", "continuation")):
        return False
    if cfg.min_momentum > 0:
        vol = sum(x.volume for x in last3)
        return vol > 0 and sig["side"] * sum(x.delta for x in last3) / vol >= cfg.min_momentum
    return True


def _hhmm(ts: float) -> str:
    t = time.gmtime(ts + 19800)
    return f"{t.tm_hour:02d}:{t.tm_min:02d}"


# Point targets (T1, T2) from entry, per market. NATURALGAS is a first guess: no data recorded yet to check it against.
POINTS = {"NIFTY": (30, None), "BANKNIFTY": (80, 120), "SENSEX": (100, None), "CRUDEOIL": (25, None), "NATURALGAS": (3, None)}


def mark_points(sigs: list[dict], bars: list[dict], tf: int, underlying: str) -> None:
    """Adds x["pt"] = {t1, t2, hit1, hit2, stopped} to each signal: did price reach the point targets from the entry
    (the close of the signal candle) before the strategy stop? A candle that touches both counts as stopped first."""
    p1, p2 = POINTS.get(underlying, (None, None))
    if not p1:
        return
    for x in sigs:
        s, t1, t2 = x["side"], x["entry"] + x["side"] * p1, x["entry"] + x["side"] * p2 if p2 else None
        pt = x["pt"] = {"t1": t1, "t2": t2, "hit1": False, "hit2": False, "stopped": False, "end": None}
        for b in bars:
            if b["t"] < x["t"] + tf:
                continue
            stop = x.get("stop0", x["stop"])
            if (b["l"] <= stop) if s > 0 else (b["h"] >= stop):
                pt["stopped"], pt["end"] = True, b["t"]
                break
            pt["hit1"] = pt["hit1"] or ((b["h"] >= t1) if s > 0 else (b["l"] <= t1))
            pt["hit2"] = bool(t2) and (pt["hit2"] or ((b["h"] >= t2) if s > 0 else (b["l"] <= t2)))
            if pt["hit1"] and (pt["hit2"] or not t2):
                pt["end"] = b["t"]
                break


def _warnings(trade: dict, prior: list[FootprintBar], b: FootprintBar, prev: FootprintBar, depth: float | None, cfg: OFConfig, row: float) -> list[str]:
    """Signs on a closed candle that an open trade may be turning against its owner (a prompt to take profit or tighten the stop)."""
    s, out = trade["side"], []   # (closing back inside value was tried as a third warning: it fired on most trades and acting on it cost R)
    opp = evaluate_bar(prior, b, depth, cfg)
    if opp and opp["side"] == -s and not opp["setup"].startswith(("breakout", "continuation")):
        out.append("opposite setup: " + opp["setup"])
    if b.volume and prev.volume and b.delta * s <= -WARN_FLOW * b.volume and prev.delta * s <= -WARN_FLOW * prev.volume:
        out.append("two candles of aggressive " + ("buying" if s < 0 else "selling"))
    return out


def run(dicts: list[dict], row: float, tf: int, cfg: OFConfig, now: float, session: tuple[str, str] | None = None, opens: str | None = None, trail: bool = False) -> list[dict]:
    """dicts: footprint bars of one session (to_dict() plus optional 'depth'). One trade at a time.
    session = (no new trade from, close all at) as IST "HH:MM"; an open trade is closed at the close of the candle that ends at that time.
    opens = the market's opening time "HH:MM": the warm-up hour counts from it (without it, from the first candle).
    trail = continuation trades trail their stop instead of aiming at a fixed 2R."""
    no_new, close_at = session or ("99:99", "99:99")
    warm_until = f"{int(opens[:2]) + 1:02d}{opens[2:]}" if opens else None
    bars = [FootprintBar(d["t"], row, d["o"], d["h"], d["l"], d["c"], {float(p): v for p, v in d["levels"].items()},
                         d["delta"], d["volume"], cvd=d.get("cvd", 0.0)) for d in dicts]
    out, open_ = [], None
    for i, b in enumerate(bars):
        if open_:
            s, risk = open_["side"], abs(open_["entry"] - open_["stop0"])
            hit_stop = (b.low <= open_["stop"]) if s > 0 else (b.high >= open_["stop"])
            hit_target = not open_["trail"] and ((b.high >= open_["target"]) if s > 0 else (b.low <= open_["target"]))
            if hit_stop:  # if one bar touches both, assume the stop came first
                open_.update(result="stop" if open_["stop"] == open_["stop0"] else "trail", r=round((open_["stop"] - open_["entry"]) * s / risk, 2))
                open_ = None
            elif hit_target:
                open_.update(result="target", r=round(abs(open_["target"] - open_["entry"]) / risk, 2))
                open_ = None
            elif _hhmm(b.start + tf) >= close_at:
                open_.update(result="time exit", r=round((b.close - open_["entry"]) * s / risk, 2))
                open_ = None
            else:
                open_["r"] = round((b.close - open_["entry"]) * s / risk, 2)
                if b.start + tf > now:  # still forming: no trail or warning from half a candle
                    continue
                if open_["trail"]:
                    open_["best"] = max(open_["best"], ((b.high if s > 0 else b.low) - open_["entry"]) * s / risk)
                    if open_["best"] >= TRAIL_AFTER:
                        last = bars[max(0, i - TRAIL_BARS + 1):i + 1]
                        new_stop = min(x.low for x in last) - row if s > 0 else max(x.high for x in last) + row
                        open_["stop"] = round(max(open_["stop"], new_stop) if s > 0 else min(open_["stop"], new_stop), 2)
                for why in _warnings(open_, bars[:i], b, bars[i - 1], depth=dicts[i].get("depth"), cfg=cfg, row=row):
                    open_["warn"].append({"t": b.start, "why": why, "r": open_["r"]})
                continue
            # the trade ended on this candle: a new signal may still come from it (a reversal arrives exactly as the old trade stops)
        if b.start + tf > now or (_hhmm(b.start) < warm_until or i < max(3, WARMUP_SEC // tf // 2) if warm_until else b.start - bars[0].start < WARMUP_SEC) or _hhmm(b.start + tf) >= no_new:
            continue
        sig = evaluate_bar(bars[:i], b, dicts[i].get("depth"), cfg)
        if sig and not _selected(sig, bars[max(0, i - 2):i + 1], cfg):
            sig = None
        if sig:
            open_ = {**sig, "result": "open", "r": 0.0, "stop0": sig["stop"], "trail": trail and sig["setup"].startswith("continuation"), "best": 0.0, "warn": []}
            out.append(open_)
    return out
