import numpy as np
import pandas as pd


def synthetic(days: int = 40, interval_min: int = 5, start_price: float = 24000.0, seed: int = 7) -> pd.DataFrame:
    """Regime-switching random walk, NSE session 09:15-15:30. For demos/tests only."""
    rng = np.random.default_rng(seed)
    per_day = (375 // interval_min)
    idx = []
    for d in pd.bdate_range(end=pd.Timestamp.today().normalize(), periods=days):
        idx += list(pd.date_range(d + pd.Timedelta(hours=9, minutes=15), periods=per_day, freq=f"{interval_min}min"))
    n = len(idx)
    drift = np.repeat(rng.normal(0, 0.6, n // 60 + 1), 60)[:n]
    ret = drift * 0.15 + rng.normal(0, 8, n)
    close = start_price + np.cumsum(ret)
    open_ = np.concatenate([[start_price], close[:-1]])
    spread = np.abs(rng.normal(0, 5, n))
    vol = rng.integers(2000, 20000, n)
    return pd.DataFrame({"open": open_, "high": np.maximum(open_, close) + spread, "low": np.minimum(open_, close) - spread,
                         "close": close, "volume": vol}, index=pd.DatetimeIndex(idx))
