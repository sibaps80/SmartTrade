"""KAVACH port (a TradingView Pine v6 indicator): trend flip -> trigger level -> breakout confirmation -> stop-and-reverse trade.

A faithful replay of the script's closed-candle logic on our bar dicts ({"t", "o", "h", "l", "c", "volume"}, oldest first). Pure functions, no I/O.
Feed it consecutive sessions in one list, as a chart does: the moving average, ATR and trend carry over from one day to the next.

Ported exactly:   ta.supertrend (hl2, Wilder ATR, band locking, first-bars rule), ta.ema / ta.sma / ta.atr seeding, the flip / pending /
                  trigger state machine, Close and Wick breakout tests, the VWAP side filter, the three stop types, entry hours, the order
                  stop -> opposite signal -> square-off, and a same-candle reversal.
Not ported:       the supply / demand zones (they only draw boxes and never change a signal or trade), the live-candle arrow preview, panel, alerts.
Entry is the close of the signal candle (as the script does), so a real order would fill a little worse; costs are the caller's business.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class KavachCfg:
    ma_type: str = "EMA"            # "EMA" | "SMA"
    ma_len: int = 20
    flip_mode: str = "ATR trail"    # "ATR trail" | "MA cross"
    st_mult: float = 1.5
    st_len: int = 10
    brk_mode: str = "Close"         # "Close" | "Wick"
    use_vwap: bool = False
    sl_type: str = "ATR"            # "ATR" | "Previous candle high/low" | "Signal candle high/low"
    sl_mult: float = 1.5
    sl_buf: float = 0.0
    use_time: bool = True
    t_start: int = 915              # IST HHMM: first entry / no new entries from / square off (script: MCX crude 900 / 2300 / 2320)
    t_last: int = 1500
    t_exit: int = 1520


def rma(vals: list, n: int) -> list:
    """Pine ta.rma: None until n values exist, seeded with their simple average, then Wilder smoothing."""
    out, prev = [None] * len(vals), None
    for i, v in enumerate(vals):
        if v is None:
            continue
        if prev is None:
            if i >= n - 1 and all(x is not None for x in vals[i - n + 1:i + 1]):
                prev = sum(vals[i - n + 1:i + 1]) / n
                out[i] = prev
        else:
            prev = (prev * (n - 1) + v) / n
            out[i] = prev
    return out


def true_range(bars: list[dict]) -> list[float]:
    return [b["h"] - b["l"] if i == 0 else max(b["h"] - b["l"], abs(b["h"] - bars[i - 1]["c"]), abs(b["l"] - bars[i - 1]["c"])) for i, b in enumerate(bars)]


def atr(bars: list[dict], n: int) -> list:
    return rma(true_range(bars), n)


def sma(vals: list[float], n: int) -> list:
    return [sum(vals[i - n + 1:i + 1]) / n if i >= n - 1 else None for i in range(len(vals))]


def ema(vals: list[float], n: int) -> list:
    """Pine ta.ema: starts at the simple average of the first n values."""
    out, k = [None] * len(vals), 2 / (n + 1)
    for i in range(n - 1, len(vals)):
        out[i] = sum(vals[:n]) / n if i == n - 1 else k * vals[i] + (1 - k) * out[i - 1]
    return out


def supertrend(bars: list[dict], mult: float, n: int) -> tuple[list, list]:
    """Pine ta.supertrend. Returns (line, direction): direction -1 = up trend, 1 = down trend; line is None until the ATR exists."""
    a = atr(bars, n)
    line, direction = [None] * len(bars), [None] * len(bars)
    lower = upper = 0.0   # nz(previous band) is 0 before the first band
    prev_line = prev_upper = None
    for i, b in enumerate(bars):
        if a[i] is None:
            direction[i] = 1
            prev_line = None
            continue
        src = (b["h"] + b["l"]) / 2
        lo, up = src - mult * a[i], src + mult * a[i]
        prev_lower, prev_upper = lower, upper
        prev_close = bars[i - 1]["c"] if i else None
        lower = lo if (lo > prev_lower or (prev_close is not None and prev_close < prev_lower)) else prev_lower
        upper = up if (up < prev_upper or (prev_close is not None and prev_close > prev_upper)) else prev_upper
        if i == 0 or a[i - 1] is None:   # the bar after the first ATR still reads as a down trend
            d = 1
        elif prev_line == prev_upper:
            d = -1 if b["c"] > upper else 1
        else:
            d = 1 if b["c"] < lower else -1
        direction[i] = d
        line[i] = lower if d == -1 else upper
        prev_line = line[i]
    return line, direction


def _hhmm(ts: float) -> int:
    s = int(ts + 19800) % 86400
    return s // 3600 * 100 + s % 3600 // 60


def replay(bars: list[dict], tf: int = 300, cfg: KavachCfg | None = None) -> tuple[list[dict], list[dict]]:
    """Returns (signals, trades). signals: every BULLISH / BEARISH candle {"t", "side", "trigger", "flip_t"}.
    trades: {"t", "side", "setup", "entry", "stop", "stop0", "target", "result", "r", "pts", "exit_t", "exit"}; the last may be "open"."""
    cfg = cfg or KavachCfg()
    n = len(bars)
    if not n:
        return [], []
    closes = [b["c"] for b in bars]
    ma = (ema if cfg.ma_type == "EMA" else sma)(closes, cfg.ma_len)
    a14 = atr(bars, 14)
    st, sd = supertrend(bars, cfg.st_mult, cfg.st_len)
    side = 0
    pending, trigger, trig_bar, flip_t = False, None, 0, None
    pos, entry_px, stop_px, entry_bar, trade = 0, None, None, None, None
    signals, trades = [], []
    day, pv, vv, vwap = None, 0.0, 0.0, None
    for i, b in enumerate(bars):
        d = (int(b["t"] + 19800)) // 86400
        if d != day:
            day, pv, vv = d, 0.0, 0.0
        pv += (b["h"] + b["l"] + b["c"]) / 3 * b.get("volume", 0)
        vv += b.get("volume", 0)
        vwap = pv / vv if vv else None
        if cfg.flip_mode == "ATR trail":
            up_now, dn_now = st[i] is not None and sd[i] < 0, st[i] is not None and sd[i] > 0
        else:
            up_now = ma[i] is not None and b["c"] > ma[i]
            dn_now = ma[i] is not None and b["c"] < ma[i]
        flip_up, flip_dn = side != 1 and up_now, side != -1 and dn_now
        if flip_up or flip_dn:                     # a trigger that was never broken is cancelled
            side = 1 if flip_up else -1
            trigger, trig_bar, flip_t, pending = (b["h"] if flip_up else b["l"]), i, b["t"], True
        can_break = pending and i > trig_bar
        up_test, dn_test = (b["c"], b["c"]) if cfg.brk_mode == "Close" else (b["h"], b["l"])
        broke_up = can_break and side == 1 and up_test > trigger
        broke_dn = can_break and side == -1 and dn_test < trigger
        if broke_up or broke_dn:
            pending = False
        bullish = broke_up and (not cfg.use_vwap or vwap is None or b["c"] > vwap)
        bearish = broke_dn and (not cfg.use_vwap or vwap is None or b["c"] < vwap)
        if bullish or bearish:
            signals.append({"t": b["t"], "side": 1 if bullish else -1, "trigger": trigger, "flip_t": flip_t})

        hhmm, close_hm = _hhmm(b["t"]), _hhmm(b["t"] + tf)
        can_enter = not cfg.use_time or cfg.t_start <= hhmm < cfg.t_last
        eod_bar = cfg.use_time and (close_hm >= cfg.t_exit or close_hm < cfg.t_start)
        if pos != 0 and i > entry_bar:             # stop, then the opposite signal, then square-off
            reason = px = None
            if (b["l"] <= stop_px) if pos > 0 else (b["h"] >= stop_px):
                reason, px = "stop", min(stop_px, b["o"]) if pos > 0 else max(stop_px, b["o"])
            elif (pos > 0 and bearish) or (pos < 0 and bullish):
                reason, px = "opposite signal", b["c"]
            elif eod_bar:
                reason, px = "square-off", b["c"]
            if reason:
                pts = (px - entry_px) * pos
                risk = abs(entry_px - trade["stop0"])
                trade.update(result="stop" if reason == "stop" else "exit", exit=reason, exit_t=b["t"], pts=round(pts, 4), r=round(pts / risk, 2) if risk else 0.0)
                trades.append(trade)
                pos, trade = 0, None
        go_long, go_short = bullish and can_enter and pos <= 0, bearish and can_enter and pos >= 0
        if go_long or go_short:
            pos = 1 if go_long else -1
            entry_px, entry_bar = b["c"], i
            if cfg.sl_type == "ATR":
                stop_px = b["c"] - pos * cfg.sl_mult * a14[i] if a14[i] is not None else None
            else:
                prev = cfg.sl_type == "Previous candle high/low" and i > 0
                hi, lo = (bars[i - 1]["h"], bars[i - 1]["l"]) if prev else (b["h"], b["l"])
                if pos > 0 and lo >= b["c"]:       # that candle is on the wrong side of the entry: use the signal candle
                    lo = b["l"]
                if pos < 0 and hi <= b["c"]:
                    hi = b["h"]
                stop_px = lo - cfg.sl_buf if pos > 0 else hi + cfg.sl_buf
            if stop_px is None:                    # no ATR yet: the script would carry on with a na stop; we do not trade
                pos = 0
                continue
            trade = {"t": b["t"], "side": pos, "setup": "kavach: " + ("bullish" if pos > 0 else "bearish") + " breakout", "entry": entry_px,
                     "stop": stop_px, "stop0": stop_px, "target": None, "result": "open", "r": 0.0, "pts": 0.0, "flip_t": flip_t}
    if trade:                                      # still open: marked at the last close
        risk = abs(entry_px - trade["stop0"])
        trade["pts"] = round((bars[-1]["c"] - entry_px) * pos, 4)
        trade["r"] = round(trade["pts"] / risk, 2) if risk else 0.0
        trades.append(trade)
    return signals, trades


# ---- KAVACH + orderflow: the trend signal, confirmed by who was aggressive ----
FLOW_BARS, FLOW_MIN = 3, 0.30   # the signal candle and the two before it: net delta on the trade's side, as a share of the volume whose side is known
MCX_HOURS = {"t_start": 900, "t_last": 2300, "t_exit": 2320}


def with_flow(bars: list[dict], tf: int, cfg: KavachCfg) -> list[dict]:
    """replay()'s trades, each with "flow" (see above), "known" (% of that volume with a known side) and "ok" (flow confirms it).
    An unconfirmed trade still counts as KAVACH's position: the opposite signal that ends a confirmed trade needs no confirmation."""
    at = {b["t"]: i for i, b in enumerate(bars)}
    trades = replay(bars, tf, cfg)[1]
    for x in trades:
        w = bars[max(0, at[x["t"]] - FLOW_BARS + 1):at[x["t"]] + 1]
        vol = sum(b["volume"] for b in w)
        known = sum(b["volume"] * (100 if b.get("coverage") is None else b["coverage"]) / 100 for b in w)
        flow = x["side"] * sum(b["delta"] for b in w) / max(1, known)
        x.update(flow=round(flow, 2), known=round(100 * known / max(1, vol)), ok=flow >= FLOW_MIN)
    return trades


def tag(sigs: list[dict], bars: list[dict]):
    """Marks each of our own signals with "kavach": True when KAVACH's trend at the signal candle points the same way, else False."""
    cfg = KavachCfg()
    trend = {b["t"]: -d for b, d in zip(bars, supertrend(bars, cfg.st_mult, cfg.st_len)[1])}
    for x in sigs:
        x["kavach"] = trend[x["t"]] == x["side"]
