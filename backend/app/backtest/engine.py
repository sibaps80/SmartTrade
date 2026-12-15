import itertools
import math
import numpy as np
import pandas as pd
from .. import indicators as ind
from .strategies import STRATEGIES, COMMON

MAX_COMBOS = 1000


def simulate(df: pd.DataFrame, sig: pd.Series, atr: pd.Series, sl_atr: float, tp_atr: float,
             max_hold: int, qty: int, cost: float, squareoff_minute: int = 15 * 60 + 15):
    """Bar-by-bar. Entry at next open; SL checked before TP inside a bar (conservative).
    Positions are flat at squareoff time / end of day. cost = points per side (slippage+fees)."""
    o, h, l, c = (df[k].to_numpy() for k in ("open", "high", "low", "close"))
    s, a = sig.to_numpy(), atr.to_numpy()
    idx = df.index
    day = idx.normalize().to_numpy()
    mins = (idx.hour * 60 + idx.minute).to_numpy()
    trades = []
    pos = 0
    entry = sl = tp = 0.0
    ebar = 0
    n = len(df)
    for i in range(1, n):
        new_day = day[i] != day[i - 1]
        if pos:
            exit_px = None
            reason = ""
            if new_day:  # carried overnight by data gap -> close at prior close
                exit_px, reason = c[i - 1], "eod"
            elif pos > 0:
                if l[i] <= sl:
                    exit_px, reason = min(sl, o[i]), "sl"
                elif h[i] >= tp:
                    exit_px, reason = max(tp, o[i]), "tp"
            else:
                if h[i] >= sl:
                    exit_px, reason = max(sl, o[i]), "sl"
                elif l[i] <= tp:
                    exit_px, reason = min(tp, o[i]), "tp"
            if exit_px is None and max_hold and i - ebar >= max_hold:
                exit_px, reason = c[i], "time"
            if exit_px is None and mins[i] >= squareoff_minute:
                exit_px, reason = c[i], "eod"
            if exit_px is not None:
                pnl = (exit_px - entry) * pos - 2 * cost
                trades.append((idx[ebar], idx[i], pos, entry, exit_px, pnl * qty, reason))
                pos = 0
        if not pos and s[i - 1] != 0 and not np.isnan(a[i - 1]) and mins[i] < squareoff_minute - 15 and not new_day:
            pos, entry, ebar = int(s[i - 1]), o[i], i
            d = a[i - 1]
            sl, tp = entry - pos * sl_atr * d, entry + pos * tp_atr * d
    return trades


def metrics(trades, qty):
    if not trades:
        return {"trades": 0, "net": 0.0, "win_rate": 0.0, "profit_factor": 0.0, "max_dd": 0.0,
                "avg_trade": 0.0, "sharpe": 0.0}
    pnl = np.array([t[5] for t in trades])
    eq = np.cumsum(pnl)
    dd = float((np.maximum.accumulate(np.maximum(eq, 0)) - eq).max())
    gp, gl = pnl[pnl > 0].sum(), -pnl[pnl < 0].sum()
    daily = pd.Series(pnl, index=[t[1].normalize() for t in trades]).groupby(level=0).sum()
    sharpe = float(daily.mean() / daily.std(ddof=0) * math.sqrt(252)) if len(daily) > 1 and daily.std(ddof=0) > 0 else 0.0
    return {"trades": len(pnl), "net": round(float(pnl.sum()), 2), "win_rate": round(float((pnl > 0).mean() * 100), 1),
            "profit_factor": round(float(gp / gl), 2) if gl > 0 else (999.0 if gp > 0 else 0.0),
            "max_dd": round(dd, 2), "avg_trade": round(float(pnl.mean()), 2), "sharpe": round(sharpe, 2)}


def expand_grid(grid: dict) -> list[dict]:
    keys = list(grid)
    combos = [dict(zip(keys, v)) for v in itertools.product(*[grid[k] if isinstance(grid[k], list) else [grid[k]] for k in keys])]
    if len(combos) > MAX_COMBOS:
        raise ValueError(f"{len(combos)} combinations exceeds limit of {MAX_COMBOS}")
    return combos


def run_grid(df: pd.DataFrame, strategy: str, grid: dict, qty: int = 1, cost: float = 0.0, top_trades: bool = True,
             squareoff_minute: int = 15 * 60 + 15):
    if strategy not in STRATEGIES:
        raise ValueError(f"unknown strategy {strategy}")
    st = STRATEGIES[strategy]
    allowed = {**st["params"], **COMMON}
    bad = set(grid) - set(allowed)
    if bad:
        raise ValueError(f"unknown params: {sorted(bad)}")
    full = {k: grid.get(k, [v]) for k, v in allowed.items()}
    combos = expand_grid(full)
    results, atr_cache, sig_cache = [], {}, {}
    for p in combos:
        sp = {k: p[k] for k in st["params"]}
        sk = tuple(sorted(sp.items()))
        if sk not in sig_cache:
            sig_cache[sk] = st["fn"](df, sp)
        an = int(p["atr_n"])
        if an not in atr_cache:
            atr_cache[an] = ind.atr(df, an)
        tr = simulate(df, sig_cache[sk], atr_cache[an], p["sl_atr"], p["tp_atr"], int(p["max_hold"]), qty, cost, squareoff_minute)
        results.append({"params": p, **metrics(tr, qty), "_trades": tr})
    results.sort(key=lambda r: r["net"], reverse=True)
    out = []
    for i, r in enumerate(results):
        tr = r.pop("_trades")
        if i < 20:  # ship equity + trades only for the top 20 to keep payload small
            r["equity"] = [[t[1].isoformat(), round(float(e), 2)] for t, e in zip(tr, np.cumsum([t[5] for t in tr]))]
            r["trade_list"] = [{"entry_time": t[0].isoformat(), "exit_time": t[1].isoformat(), "side": "LONG" if t[2] > 0 else "SHORT",
                                "entry": round(float(t[3]), 2), "exit": round(float(t[4]), 2), "pnl": round(float(t[5]), 2), "reason": t[6]} for t in tr]
        out.append(r)
    return out
