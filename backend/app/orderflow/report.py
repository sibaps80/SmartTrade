"""Trade statistics and a transaction-cost model for replayed auction signals (auction.run output). Pure functions, no I/O.

Costs are a round trip on the futures contract and are ASSUMPTIONS to be replaced with the broker's contract note:
  charges   a share of the entry price (STT / CTT, exchange fee, brokerage, GST rolled into one number)
  slippage  points lost on each of the two fills
Option trades cost differently; this model does not describe them.
"""
from __future__ import annotations

COSTS = {"NIFTY": (0.026, 1.0), "BANKNIFTY": (0.026, 2.0), "SENSEX": (0.026, 3.0), "CRUDEOIL": (0.015, 1.0), "NATURALGAS": (0.015, 0.1)}   # (% of price, points per fill)


def cost_r(trade: dict, underlying: str, scale: float = 1.0) -> float:
    """Round-trip cost of a signal in R (the trade's initial risk is entry - stop0)."""
    pct, slip = COSTS[underlying]
    risk = abs(trade["entry"] - trade["stop0"])
    return scale * (trade["entry"] * pct / 100 + 2 * slip) / risk if risk else 0.0


def stats(rs: list[float]) -> dict:
    """Win rate, profit factor, expectancy, total and maximum drawdown (all in R) for trades in time order."""
    wins, losses = [x for x in rs if x > 0], [-x for x in rs if x < 0]
    eq = peak = dd = 0.0
    for x in rs:
        eq += x
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    return {"n": len(rs), "win_rate": len(wins) / len(rs) if rs else 0.0, "profit_factor": sum(wins) / sum(losses) if losses else None,
            "expectancy": sum(rs) / len(rs) if rs else 0.0, "total": sum(rs), "max_drawdown": dd}
