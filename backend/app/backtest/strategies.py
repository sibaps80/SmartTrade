"""Candle-based strategies built on the common indicator module.

Each strategy: PARAMS (defaults) + signals(df, p) -> Series of +1 (enter long), -1 (enter short), 0.
Signals fire on bar close; the engine enters at the NEXT bar open.
"""
import numpy as np
import pandas as pd
from .. import indicators as ind


def _cross_up(a, b):
    return (a > b) & (a.shift() <= b.shift())


def _cross_dn(a, b):
    return (a < b) & (a.shift() >= b.shift())


def _sig(long, short):
    return pd.Series(np.where(long, 1, np.where(short, -1, 0)), index=long.index)


def ema_cross(df, p):
    f, s = ind.ema(df.close, int(p["fast"])), ind.ema(df.close, int(p["slow"]))
    ok = ind.adx(df, int(p["adx_n"]))["adx"] >= p["adx_min"]
    return _sig(_cross_up(f, s) & ok, _cross_dn(f, s) & ok)


def bb_reversion(df, p):
    bb, r = ind.bollinger(df.close, int(p["bb_n"]), p["bb_k"]), ind.rsi(df.close, int(p["rsi_n"]))
    return _sig((df.close < bb.lower) & (r < p["rsi_os"]), (df.close > bb.upper) & (r > p["rsi_ob"]))


def bb_breakout(df, p):
    bb = ind.bollinger(df.close, int(p["bb_n"]), p["bb_k"])
    ok = ind.adx(df, 14)["adx"] >= p["adx_min"]
    return _sig(_cross_up(df.close, bb.upper) & ok, _cross_dn(df.close, bb.lower) & ok)


def vwap_trend(df, p):
    v, a, r = ind.vwap(df), ind.adx(df, 14), ind.rsi(df.close, int(p["rsi_n"]))
    trend = a["adx"] >= p["adx_min"]
    return _sig(_cross_up(df.close, v) & trend & (a.plus_di > a.minus_di) & (r > p["rsi_mid"]),
                _cross_dn(df.close, v) & trend & (a.minus_di > a.plus_di) & (r < p["rsi_mid"]))


STRATEGIES = {
    "ema_cross": {"label": "EMA crossover (+ADX filter)", "fn": ema_cross,
                  "params": {"fast": 9, "slow": 21, "adx_n": 14, "adx_min": 20}},
    "bb_reversion": {"label": "Bollinger + RSI mean reversion", "fn": bb_reversion,
                     "params": {"bb_n": 20, "bb_k": 2.0, "rsi_n": 14, "rsi_os": 30, "rsi_ob": 70}},
    "bb_breakout": {"label": "Bollinger breakout (+ADX)", "fn": bb_breakout,
                    "params": {"bb_n": 20, "bb_k": 2.0, "adx_min": 20}},
    "vwap_trend": {"label": "VWAP trend (ADX/DI/RSI)", "fn": vwap_trend,
                   "params": {"rsi_n": 14, "rsi_mid": 50, "adx_min": 20}},
}
# Exit/risk params shared by all strategies (grid-able too)
COMMON = {"sl_atr": 1.5, "tp_atr": 3.0, "atr_n": 14, "max_hold": 0}
