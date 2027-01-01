"""Dhan scrip master: cached instrument lookup (indices, index/stock futures, equities).

Approach borrowed from renko-docker-system/backend/scrip_master.py: download Dhan's public CSV once,
cache on disk for 24h, fall back to the stale cache if the download fails.
"""
import asyncio
import io
import os
import time
import httpx
import pandas as pd

URL = "https://images.dhan.co/api-data/api-scrip-master.csv"
CACHE = os.path.join(os.environ.get("DATA_DIR", "/data"), "dhan_scrip_master.csv")
TTL = 24 * 3600
COLS = ["SEM_EXM_EXCH_ID", "SEM_SEGMENT", "SEM_SMST_SECURITY_ID", "SEM_INSTRUMENT_NAME", "SEM_TRADING_SYMBOL",
        "SEM_LOT_UNITS", "SEM_EXPIRY_DATE", "SEM_TICK_SIZE", "SEM_STRIKE_PRICE", "SEM_OPTION_TYPE", "SEM_SERIES"]

_df: pd.DataFrame | None = None
_loaded = 0.0
_lock = asyncio.Lock()

# name -> (exchange, index segment, future segment, monthly_only)
INDICES = {"NIFTY": ("NSE", "NSE_FNO", False), "BANKNIFTY": ("NSE", "NSE_FNO", True), "SENSEX": ("BSE", "BSE_FNO", True),
           "CRUDEOIL": ("MCX", "MCX_COMM", True), "NATURALGAS": ("MCX", "MCX_COMM", True)}
# P&L per point per order-quantity unit. MCX quantity is in lots; one CRUDEOIL lot = 100 barrels, one NATURALGAS lot = 1250 mmBtu.
MULTIPLIER = {"CRUDEOIL": 100, "NATURALGAS": 1250}


async def _load() -> pd.DataFrame:
    global _df, _loaded
    async with _lock:
        if _df is not None and time.time() - _loaded < TTL:
            return _df
        text = None
        if os.path.exists(CACHE) and time.time() - os.path.getmtime(CACHE) < TTL:
            text = open(CACHE, encoding="utf-8", errors="replace").read()
        if text is None:
            try:
                async with httpx.AsyncClient(timeout=120) as c:
                    r = await c.get(URL)
                    r.raise_for_status()
                text = r.text
                os.makedirs(os.path.dirname(CACHE), exist_ok=True)
                open(CACHE, "w", encoding="utf-8").write(text)
            except Exception:  # noqa: BLE001
                if not os.path.exists(CACHE):
                    raise
                text = open(CACHE, encoding="utf-8", errors="replace").read()  # stale fallback
        d = pd.read_csv(io.StringIO(text), usecols=COLS, low_memory=False, dtype={"SEM_SMST_SECURITY_ID": str})
        d["exp"] = pd.to_datetime(d["SEM_EXPIRY_DATE"], errors="coerce")
        d["sym"] = d["SEM_TRADING_SYMBOL"].astype(str).str.upper()
        _df, _loaded = d, time.time()
        return d


def _row(r, segment, instrument, label=None) -> dict:
    exp = r["exp"]
    tick = float(r["SEM_TICK_SIZE"]) if pd.notna(r["SEM_TICK_SIZE"]) else 5.0
    out = {"label": label or r["SEM_TRADING_SYMBOL"], "symbol": r["SEM_TRADING_SYMBOL"], "dhan_security_id": str(r["SEM_SMST_SECURITY_ID"]),
           "dhan_segment": segment, "instrument": instrument, "lot_size": int(float(r["SEM_LOT_UNITS"] or 1)),
           "tick": round(tick / 100, 4) if tick >= 1 else tick, "instrument_name": instrument,
           "multiplier": MULTIPLIER.get(str(r["SEM_TRADING_SYMBOL"]).split("-")[0].upper(), 1)}
    if pd.notna(exp) and "FUT" in instrument:
        und = r["SEM_TRADING_SYMBOL"].split("-")[0]
        out.update(expiry=exp.strftime("%Y-%m-%d"), kite_symbol=f"{und}{exp.strftime('%y%b').upper()}FUT",
                   kite_exchange={"BSE_FNO": "BFO", "MCX_COMM": "MCX"}.get(segment, "NFO"))
    return out


def _near_month(rows: pd.DataFrame, monthly_only: bool, n: int = 1) -> pd.DataFrame:
    today = pd.Timestamp.today().normalize()
    rows = rows[rows["exp"] >= today].sort_values("exp")
    if monthly_only and not rows.empty:  # last expiry of each calendar month
        rows = rows.groupby(rows["exp"].dt.to_period("M")).tail(1)
    return rows.head(n)


async def futures(underlying: str, n: int = 3) -> list[dict]:
    d = await _load()
    ex, seg, monthly = INDICES[underlying.upper()]
    kind = "FUTCOM" if ex == "MCX" else "FUTIDX"
    rows = d[(d.SEM_EXM_EXCH_ID == ex) & (d.SEM_INSTRUMENT_NAME == kind) & d.sym.str.startswith(underlying.upper() + "-")]
    return [_row(r, seg, kind) for _, r in _near_month(rows, monthly, n).iterrows()]


async def catalog() -> list[dict]:
    """Quick picks: each index and its near-month future."""
    d = await _load()
    out = []
    for name, (ex, seg, monthly) in INDICES.items():
        idx = d[(d.SEM_EXM_EXCH_ID == ex) & (d.SEM_SEGMENT == "I") & (d.sym == name)]
        if not idx.empty:
            out.append({**_row(idx.iloc[0], "IDX_I", "INDEX", f"{name} Index (spot)"), "lot_size": 1})
        for f in await futures(name, 1):
            out.append({**f, "label": f"{name} Future · {f['expiry']}"})
    return out


async def search(q: str, kind: str = "equity", limit: int = 20) -> list[dict]:
    """kind: equity (NSE cash) | stock_future (NSE FUTSTK, near month) | index (any index)."""
    d = await _load()
    q = q.strip().upper()
    if len(q) < 2:
        return []
    if kind == "equity":
        rows = d[(d.SEM_EXM_EXCH_ID == "NSE") & (d.SEM_SEGMENT == "E") & (d.SEM_INSTRUMENT_NAME == "EQUITY") & d.sym.str.contains(q, regex=False)]
        rows = rows.assign(_s=~rows.sym.eq(q)).sort_values(["_s", "sym"]).head(limit)
        return [_row(r, "NSE_EQ", "EQUITY", r["SEM_TRADING_SYMBOL"]) for _, r in rows.iterrows()]
    if kind == "index":
        rows = d[(d.SEM_SEGMENT == "I") & d.sym.str.contains(q, regex=False)].head(limit)
        return [{**_row(r, "IDX_I", "INDEX", f"{r['SEM_TRADING_SYMBOL']} Index"), "lot_size": 1} for _, r in rows.iterrows()]
    rows = d[(d.SEM_EXM_EXCH_ID == "NSE") & (d.SEM_INSTRUMENT_NAME == "FUTSTK") & d.sym.str.startswith(q)]
    rows = rows.assign(_u=rows.sym.str.split("-").str[0]).sort_values("exp")
    rows = rows.groupby("_u", sort=True).apply(lambda g: _near_month(g, False, 1), include_groups=False).reset_index(level=0, drop=True)
    return [_row(r, "NSE_FNO", "FUTSTK") for _, r in rows.head(limit).iterrows()]


async def fno_stocks() -> list[dict]:
    """Every NSE stock with a running futures contract, as its cash-market share: [{symbol, sid}]."""
    d = await _load()
    fut = d[(d.SEM_EXM_EXCH_ID == "NSE") & (d.SEM_INSTRUMENT_NAME == "FUTSTK") & (d["exp"] >= pd.Timestamp.today().normalize())]
    names = set(fut.sym.str.rsplit("-", n=2).str[0])   # M&M-Jan2027-FUT, BAJAJ-AUTO-Jan2027-FUT
    eq = d[(d.SEM_EXM_EXCH_ID == "NSE") & (d.SEM_INSTRUMENT_NAME == "EQUITY") & (d.SEM_SERIES == "EQ") & d.sym.isin(names)
           & ~d.sym.str.contains("NSETEST")]   # the exchange's dummy symbols
    return [{"symbol": r.sym, "sid": r.SEM_SMST_SECURITY_ID} for r in eq.sort_values("sym").itertuples()]


OPTIONS = {"NIFTY": ("NSE", "OPTIDX"), "BANKNIFTY": ("NSE", "OPTIDX"), "SENSEX": ("BSE", "OPTIDX"), "CRUDEOIL": ("MCX", "OPTFUT")}


async def atm_option(underlying: str, spot: float, side: int, today: str) -> dict:
    """The at-the-money option of the nearest expiry that is not over (today's date counts): a call for a BUY signal (side > 0), a put for a SELL.
    ATM = the strike closest to `spot` (the lower one when two are equally close)."""
    d = await _load()
    ex, kind = OPTIONS[underlying.upper()]
    kind_ce = "CE" if side > 0 else "PE"
    rows = d[(d.SEM_EXM_EXCH_ID == ex) & (d.SEM_INSTRUMENT_NAME == kind) & d.sym.str.startswith(underlying.upper() + "-") & (d.SEM_OPTION_TYPE == kind_ce)]
    rows = rows[rows["exp"].dt.normalize() >= pd.Timestamp(today)]
    if rows.empty:
        raise LookupError(f"no {kind_ce} options listed for {underlying}")
    rows = rows[rows["exp"].dt.normalize() == rows["exp"].dt.normalize().min()]
    strikes = rows["SEM_STRIKE_PRICE"].astype(float)
    pick = rows.assign(_gap=(strikes - spot).abs(), _k=strikes).sort_values(["_gap", "_k"]).iloc[0]
    out = _row(pick, INDICES[underlying.upper()][1], kind)
    return {**out, "sid": out["dhan_security_id"], "segment": out["dhan_segment"], "strike": float(pick["SEM_STRIKE_PRICE"]), "opt_type": kind_ce,
            "expiry": pick["exp"].strftime("%Y-%m-%d")}
