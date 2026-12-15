"""Reconcile tick-built footprint bars against Dhan's official 1-minute candles."""
import pandas as pd


def compare(bars: list[dict], m1: pd.DataFrame, tf: int, tick: float) -> dict:
    """bars: footprint dicts (t = epoch bar start). m1: columns ts(epoch), open, high, low, close, volume."""
    if m1.empty or not bars:
        return {"summary": {"bars": 0}, "rows": []}
    off = m1.assign(t=(m1.ts // tf * tf).astype(int)).sort_values("ts").groupby("t").agg(
        o=("open", "first"), h=("high", "max"), l=("low", "min"), c=("close", "last"), v=("volume", "sum"), n=("ts", "count"))
    rows = []
    for b in bars:
        if b["t"] not in off.index:
            continue
        r = off.loc[b["t"]]
        if r.n < tf // 60:   # official bar still forming
            continue
        rows.append({"t": b["t"], "partial": bool(b.get("partial")), "vol": b["volume"], "official_vol": float(r.v),
                     "vol_pct": round(100 * b["volume"] / r.v, 1) if r.v else None,
                     "d_open": round(b["o"] - r.o, 2), "d_high": round(b["h"] - r.h, 2),
                     "d_low": round(b["l"] - r.l, 2), "d_close": round(b["c"] - r.c, 2)})
    full = [x for x in rows if not x["partial"] and x["vol_pct"] is not None]
    if not full:
        return {"summary": {"bars": 0}, "rows": rows}
    within = lambda k, n: round(100 * sum(abs(x[k]) <= n * tick + 1e-6 for x in full) / len(full), 1)
    return {"summary": {"bars": len(full), "median_vol_pct": float(pd.Series([x["vol_pct"] for x in full]).median()),
                        "high_within_5_ticks_pct": within("d_high", 5), "low_within_5_ticks_pct": within("d_low", 5),
                        "close_within_5_ticks_pct": within("d_close", 5)}, "rows": rows}
