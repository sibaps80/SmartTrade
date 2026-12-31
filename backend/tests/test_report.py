from app.orderflow import report as rp


def test_stats():
    s = rp.stats([1.0, -1.0, 2.0, -1.0, -1.0, 1.0])
    assert s["n"] == 6 and round(s["win_rate"], 4) == 0.5 and s["profit_factor"] == 4 / 3 and s["total"] == 1.0
    assert s["max_drawdown"] == 2.0 and round(s["expectancy"], 4) == round(1 / 6, 4)
    assert rp.stats([])["n"] == 0 and rp.stats([1.0, 1.0])["profit_factor"] is None   # no losing trade: no ratio


def test_cost_in_r():
    t = {"entry": 25000.0, "stop0": 24980.0}                               # 20 points of risk
    assert round(rp.cost_r(t, "NIFTY"), 4) == round((25000 * 0.026 / 100 + 2) / 20, 4)
    assert rp.cost_r(t, "NIFTY", 2) == 2 * rp.cost_r(t, "NIFTY") and rp.cost_r(t, "NIFTY", 0) == 0
    assert rp.cost_r({"entry": 1.0, "stop0": 1.0}, "NIFTY") == 0.0         # no risk: nothing to divide by
