"""Orderflow signal rules evaluated on each closed footprint bar."""
from __future__ import annotations
import math
from dataclasses import dataclass, asdict
from .footprint import FootprintBar


@dataclass
class OFConfig:
    imb_ratio: float = 3.0         # diagonal imbalance ratio
    min_level_vol: float = 50.0    # min aggressor qty at a level to count as imbalance
    stack: int = 3                 # consecutive imbalances needed
    abs_delta_ratio: float = 0.25  # |delta|/volume for absorption
    abs_close_pct: float = 0.30    # close must be in the favourable 30% of range
    min_bar_volume: float = 500.0
    depth_ratio_min: float = 1.1   # top-20 bid/ask qty must favour direction by this factor
    use_vwap: bool = True          # long only above VWAP, short only below
    adx_min: float = 0.0           # 0 disables trend-strength filter
    reversal_setups: bool = True   # False: only breakout and continuation signals (absorption, exhaustion, divergence, trapped are dropped)
    min_momentum: float = 0.0      # a signal needs the last 3 candles' delta to be this share of their volume on its side (0 = off)


@dataclass
class Signal:
    side: int       # +1 long, -1 short
    reason: str
    bar_t: int
    price: float

    def to_dict(self):
        return asdict(self)


def _ok(v):
    return v is not None and not (isinstance(v, float) and math.isnan(v))


def evaluate(bar: FootprintBar, cfg: OFConfig, ctx: dict) -> Signal | None:
    """ctx keys (optional): vwap, adx, depth_ratio (bid qty / ask qty over 20 levels)."""
    if bar.volume < cfg.min_bar_volume:
        return None
    rng = bar.high - bar.low
    if rng <= 0:
        return None
    vwap, adx, dr = ctx.get("vwap"), ctx.get("adx"), ctx.get("depth_ratio")
    if cfg.adx_min > 0 and not (_ok(adx) and adx >= cfg.adx_min):
        return None

    def allowed(side: int) -> bool:
        if cfg.use_vwap and _ok(vwap) and (bar.close - vwap) * side < 0:
            return False
        if _ok(dr) and cfg.depth_ratio_min > 0:
            if side > 0 and dr < cfg.depth_ratio_min:
                return False
            if side < 0 and dr > 1 / cfg.depth_ratio_min:
                return False
        return True

    buys, sells = bar.imbalances(cfg.imb_ratio, cfg.min_level_vol)
    if bar.delta > 0 and bar.stacked(buys, cfg.stack) and allowed(1):
        return Signal(1, "stacked_buy_imbalance", bar.start, bar.close)
    if bar.delta < 0 and bar.stacked(sells, cfg.stack) and allowed(-1):
        return Signal(-1, "stacked_sell_imbalance", bar.start, bar.close)

    loc = (bar.close - bar.low) / rng  # 0 = closed at low, 1 = at high
    dratio = bar.delta / bar.volume
    # Absorption: aggressive selling failed to push price down (closes high) -> long
    if dratio <= -cfg.abs_delta_ratio and loc >= 1 - cfg.abs_close_pct and allowed(1):
        return Signal(1, "sell_absorption", bar.start, bar.close)
    if dratio >= cfg.abs_delta_ratio and loc <= cfg.abs_close_pct and allowed(-1):
        return Signal(-1, "buy_absorption", bar.start, bar.close)
    return None
