import asyncio

import httpx
import pandas as pd
import pytest

from app import instruments, optrade
from app.brokers import dhan

T = 1_000_000.0      # the signal candle (its close is T + 300)
NOW = T + 310
CFG = {"offset": 5.0, "lock_profit": 1000.0, "max_lots": 10, "markets": {"NIFTY": {"mode": "paper", "lots": 1}}}
CONTRACT = {"segment": "NSE_FNO", "sid": "44165", "symbol": "NIFTY-Jan2027-26100-CE", "strike": 26100.0, "opt_type": "CE", "expiry": "2027-01-05",
            "tick": 0.05, "lot_size": 65, "multiplier": 1}


class FakeIO:
    live = True

    def __init__(self, ltp=100.0):
        self.price, self.orders, self.cancelled, self.states, self.fail_place, self.next_id = ltp, [], [], {}, False, 1

    async def spot(self, u, fut):
        return 26103.0

    async def contract(self, u, side, spot):
        return dict(CONTRACT, opt_type="CE" if side > 0 else "PE")

    async def ltps(self, pairs):
        return {p: self.price for p in pairs} if self.price else {}

    async def place(self, seg, sid, side, qty, otype, price=0.0, trigger=0.0, tag=""):
        if self.fail_place:
            raise RuntimeError("boom")
        oid = f"O{self.next_id}"
        self.next_id += 1
        self.orders.append(dict(id=oid, side=side, qty=qty, type=otype, price=price, trigger=trigger))
        return oid

    async def status(self, oid):
        return self.states.get(oid, {"status": "PENDING", "avg": 0.0, "qty": 0})

    async def cancel(self, oid):
        self.cancelled.append(oid)


def sig(result="open", side=1, t=T):
    return {"NIFTY": {"security_id": "1", "signals": [{"t": t, "side": side, "setup": "breakout from value", "result": result, "r": 0.0}]}}


def trader():
    saved = []

    async def save(tr):
        saved.append(dict(tr))
    return optrade.OptionTrader(save), saved


def run(coro):
    return asyncio.run(coro)


def test_validate_and_live_confirmation():
    cur = optrade.DEFAULT_OPTIONS
    new = optrade.validate({"offset": 3, "markets": {"NIFTY": {"mode": "paper", "lots": 2}}}, cur)
    assert new["offset"] == 3 and new["markets"]["NIFTY"] == {"mode": "paper", "lots": 2} and cur["markets"]["NIFTY"]["mode"] == "off"
    for bad in ({"markets": {"NIFTY": {"mode": "yes"}}}, {"markets": {"NIFTY": {"lots": 0}}}, {"markets": {"NIFTY": {"lots": 11}}},
                {"markets": {"GOLD": {"mode": "paper"}}}, {"lock_profit": 0}, {"offset": -1}):
        with pytest.raises(ValueError):
            optrade.validate(bad, cur)
    assert optrade.newly_live(cur, optrade.validate({"markets": {"SENSEX": {"mode": "live"}}}, cur)) == ["SENSEX"]
    assert optrade.newly_live(new, new) == []


def test_limit_price_is_rounded_down_to_the_tick():
    assert optrade.down(95.03, 0.05) == 95.0 and optrade.down(95.05, 0.05) == 95.05 and optrade.down(94.99, 0.1) == 94.9


def test_paper_trade_waits_for_the_limit_fills_locks_profit_at_1000_and_exits_with_the_index_target():
    tr, saved = trader()
    io = FakeIO(100.0)
    run(tr.step(CFG, sig(), io, NOW, 300))
    [t] = tr.trades.values()
    assert (t["state"], t["limit"], t["symbol"], t["qty"], t["mode"]) == ("pending", 95.0, "NIFTY-Jan2027-26100-CE", 65, "paper")   # last 100 - 5
    io.price = 96.0
    run(tr.step(CFG, sig(), io, NOW + 5, 300))
    assert t["state"] == "pending"                                      # the market has not come down to 95
    io.price = 94.8
    run(tr.step(CFG, sig(), io, NOW + 10, 300))
    assert (t["state"], t["fill"]) == ("filled", 95.0)                  # touched: filled at the limit price
    io.price = 95.0 + 1000 / 65 - 0.1                                    # just under 1000 rupees
    run(tr.step(CFG, sig(), io, NOW + 15, 300))
    assert not t["locked"]
    io.price = 95.0 + 1000 / 65 + 0.1
    run(tr.step(CFG, sig(), io, NOW + 20, 300))
    assert t["locked"] and t["sl"] == 95.0                              # stop to cost
    io.price = 120.0
    run(tr.step(CFG, sig("target"), io, NOW + 25, 300))                 # the index reached its target
    assert (t["state"], t["exit"], t["exit_reason"]) == ("exited", 120.0, "index target") and t["pnl"] == 1625.0
    assert saved[-1]["state"] == "exited" and io.orders == []           # paper never places an order


def test_a_locked_paper_trade_that_falls_back_to_cost_is_stopped_there():
    tr, _ = trader()
    io = FakeIO(100.0)
    run(tr.step(CFG, sig(), io, NOW, 300))
    io.price = 95.0
    run(tr.step(CFG, sig(), io, NOW + 5, 300))
    io.price = 115.0
    run(tr.step(CFG, sig(), io, NOW + 10, 300))
    [t] = tr.trades.values()
    assert t["locked"]
    io.price = 94.9
    run(tr.step(CFG, sig(), io, NOW + 15, 300))
    assert (t["state"], t["exit_reason"], t["exit"]) == ("exited", "stop at cost", 94.9)


def test_an_unfilled_limit_order_is_cancelled_when_the_index_trade_ends():
    tr, _ = trader()
    io = FakeIO(100.0)
    run(tr.step(CFG, sig(), io, NOW, 300))
    run(tr.step(CFG, sig("stop"), io, NOW + 5, 300))
    [t] = tr.trades.values()
    assert t["state"] == "cancelled" and t["fill"] is None and t["pnl"] is None


def test_only_fresh_open_signals_of_markets_that_are_switched_on_are_entered():
    tr, _ = trader()
    io = FakeIO()
    run(tr.step(CFG, sig(), io, T + 300 + optrade.FRESH + 1, 300))                     # too old (e.g. found again after a restart)
    run(tr.step(CFG, sig("target"), io, NOW, 300))                                     # already over
    run(tr.step({**CFG, "markets": {"NIFTY": {"mode": "off", "lots": 1}}}, sig(), io, NOW, 300))
    run(tr.step(CFG, sig(), None, NOW, 300))                                           # not logged in to Dhan
    assert tr.trades == {}
    run(tr.step(CFG, sig(side=-1), io, NOW, 300))
    assert next(iter(tr.trades.values()))["opt"] == "PE"                               # a SELL signal buys the put
    run(tr.step(CFG, sig(side=-1), io, NOW + 5, 300))
    assert len(tr.trades) == 1                                                         # once per signal


def test_a_trade_is_left_alone_until_its_market_has_been_scanned_again_after_a_restart():
    tr, _ = trader()
    io = FakeIO()
    run(tr.step(CFG, sig(), io, NOW, 300))
    [t] = tr.trades.values()
    run(tr.step(CFG, {}, io, NOW + 5, 300))                                            # SIGNALS empty just after a restart
    assert t["state"] == "pending"
    run(tr.step(CFG, {"NIFTY": {"security_id": "1", "signals": []}}, io, NOW + 40, 300))  # scanned, and the signal is gone
    assert t["state"] == "cancelled"


def test_missing_prices_are_retried_and_nothing_is_recorded_until_there_is_one():
    tr, _ = trader()
    io = FakeIO(0)
    run(tr.step(CFG, sig(), io, NOW, 300))
    assert tr.trades == {} and "NIFTY" in tr.errors
    io.price = 50.0
    run(tr.step(CFG, sig(), io, NOW + 5, 300))
    assert len(tr.trades) == 1 and "NIFTY" not in tr.errors


def test_a_premium_too_low_for_the_offset_is_skipped():
    tr, _ = trader()
    run(tr.step(CFG, sig(), FakeIO(4.0), NOW, 300))
    assert next(iter(tr.trades.values()))["state"] == "skipped"


LIVE = {**CFG, "markets": {"NIFTY": {"mode": "live", "lots": 2}}}


def test_live_trade_orders_a_limit_buy_places_the_stop_at_cost_and_sells_at_market_when_the_index_target_comes():
    tr, _ = trader()
    io = FakeIO(100.0)
    run(tr.step(LIVE, sig(), io, NOW, 300))
    [t] = tr.trades.values()
    assert io.orders == [dict(id="O1", side="BUY", qty=130, type="LIMIT", price=95.0, trigger=0.0)]    # 2 lots x 65
    run(tr.step(LIVE, sig(), io, NOW + 5, 300))
    assert t["state"] == "pending"
    io.states["O1"] = {"status": "TRADED", "avg": 94.95, "qty": 130}
    io.price = 94.95 + 1000 / 130 + 0.2
    run(tr.step(LIVE, sig(), io, NOW + 10, 300))
    assert t["state"] == "filled" and t["fill"] == 94.95 and t["locked"]
    assert io.orders[-1] == dict(id="O2", side="SELL", qty=130, type="STOP_LOSS_MARKET", price=0.0, trigger=94.95)
    io.price = 130.0
    run(tr.step(LIVE, sig("target"), io, NOW + 15, 300))
    assert io.cancelled == ["O2"] and io.orders[-1]["type"] == "MARKET" and io.orders[-1]["side"] == "SELL" and t["state"] == "exiting"
    io.states["O3"] = {"status": "TRADED", "avg": 129.5, "qty": 130}
    run(tr.step(LIVE, sig("target"), io, NOW + 20, 300))
    assert (t["state"], t["exit"], t["pnl"]) == ("exited", 129.5, round((129.5 - 94.95) * 130, 2))


def test_live_stop_at_cost_hit_at_the_exchange_closes_the_trade():
    tr, _ = trader()
    io = FakeIO(100.0)
    run(tr.step(LIVE, sig(), io, NOW, 300))
    io.states["O1"] = {"status": "TRADED", "avg": 95.0, "qty": 130}
    io.price = 120.0
    run(tr.step(LIVE, sig(), io, NOW + 5, 300))
    io.states["O2"] = {"status": "TRADED", "avg": 94.8, "qty": 130}
    io.price = 94.8
    run(tr.step(LIVE, sig(), io, NOW + 10, 300))
    [t] = tr.trades.values()
    assert (t["state"], t["exit_reason"], t["exit"]) == ("exited", "stop at cost", 94.8) and len(io.orders) == 2   # no extra sell order


def test_live_unfilled_order_is_cancelled_but_a_fill_that_slipped_in_is_sold():
    tr, _ = trader()
    io = FakeIO(100.0)
    run(tr.step(LIVE, sig(), io, NOW, 300))
    run(tr.step(LIVE, sig("stop"), io, NOW + 5, 300))
    [t] = tr.trades.values()
    assert io.cancelled == ["O1"] and t["state"] == "cancelled"
    tr2, _ = trader()
    io2 = FakeIO(100.0)
    run(tr2.step(LIVE, sig(), io2, NOW, 300))
    io2.states["O1"] = {"status": "PART_TRADED", "avg": 95.0, "qty": 50}   # filled in part while we were cancelling
    run(tr2.step(LIVE, sig("stop"), io2, NOW + 5, 300))
    [t2] = tr2.trades.values()
    assert t2["state"] == "exiting" and t2["qty"] == 50 and io2.orders[-1]["qty"] == 50 and io2.orders[-1]["type"] == "MARKET"


def test_a_failed_live_order_is_never_retried():
    tr, _ = trader()
    io = FakeIO(100.0)
    io.fail_place = True
    run(tr.step(LIVE, sig(), io, NOW, 300))
    io.fail_place = False
    run(tr.step(LIVE, sig(), io, NOW + 5, 300))
    [t] = tr.trades.values()
    assert t["state"] == "rejected" and io.orders == []


def test_a_failed_live_sell_is_flagged_not_retried():
    tr, _ = trader()
    io = FakeIO(100.0)
    run(tr.step(LIVE, sig(), io, NOW, 300))
    io.states["O1"] = {"status": "TRADED", "avg": 95.0, "qty": 130}
    run(tr.step(LIVE, sig(), io, NOW + 5, 300))
    io.fail_place = True
    run(tr.step(LIVE, sig("target"), io, NOW + 10, 300))
    [t] = tr.trades.values()
    assert t["state"] == "exit_failed" and "by hand" in t["note"]


def test_atm_option_picks_the_nearest_live_expiry_and_the_closest_strike(monkeypatch):
    rows = []
    for exp in ("2026-12-30", "2027-01-05", "2027-01-12"):
        for k in (26000, 26050, 26100, 26150):
            for ot in ("CE", "PE"):
                rows.append({"SEM_EXM_EXCH_ID": "NSE", "SEM_SEGMENT": "D", "SEM_SMST_SECURITY_ID": f"{exp}{k}{ot}", "SEM_INSTRUMENT_NAME": "OPTIDX",
                             "SEM_TRADING_SYMBOL": f"NIFTY-{exp}-{k}-{ot}", "SEM_LOT_UNITS": 65.0, "SEM_EXPIRY_DATE": exp + " 14:30:00", "SEM_TICK_SIZE": 5.0,
                             "SEM_STRIKE_PRICE": float(k), "SEM_OPTION_TYPE": ot})
    d = pd.DataFrame(rows)
    d["exp"] = pd.to_datetime(d["SEM_EXPIRY_DATE"])
    d["sym"] = d["SEM_TRADING_SYMBOL"].str.upper()

    async def fake():
        return d
    monkeypatch.setattr(instruments, "_load", fake)
    c = run(instruments.atm_option("NIFTY", 26074.0, 1, "2026-12-31"))
    assert (c["opt_type"], c["strike"], c["expiry"], c["lot_size"], c["tick"], c["segment"]) == ("CE", 26050.0, "2027-01-05", 65, 0.05, "NSE_FNO")
    c = run(instruments.atm_option("NIFTY", 26075.0, -1, "2026-12-31"))
    assert (c["opt_type"], c["strike"]) == ("PE", 26050.0)                                  # equally close: the lower strike
    assert run(instruments.atm_option("NIFTY", 26100.0, 1, "2026-12-30"))["expiry"] == "2026-12-30"   # an option that expires today still counts


def test_dhan_order_and_quote_requests(monkeypatch):
    seen = []

    def handler(req):
        seen.append((req.method, req.url.path, req.content.decode()))
        if req.url.path.endswith("/marketfeed/ltp"):
            return httpx.Response(200, json={"data": {"NSE_FNO": {"44165": {"last_price": 101.5}}}, "status": "success"})
        if req.method == "GET":
            return httpx.Response(200, json={"orderStatus": "TRADED", "averageTradedPrice": 94.95, "filledQty": 65})
        return httpx.Response(200, json={"orderId": "123", "orderStatus": "PENDING"})
    real = httpx.AsyncClient
    monkeypatch.setattr(dhan.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))

    async def go():
        q = await dhan.ltp("C1", "tok", {("NSE_FNO", "44165")})
        oid = await dhan.place("C1", "tok", "NSE_FNO", "44165", "BUY", 65, "LIMIT", price=95.0, tag="opt1")
        sl = await dhan.place("C1", "tok", "NSE_FNO", "44165", "SELL", 65, "STOP_LOSS_MARKET", trigger=95.0)
        st = await dhan.order_status("C1", "tok", oid)
        await dhan.cancel("C1", "tok", oid)
        return q, oid, sl, st
    q, oid, sl, st = run(go())
    assert q == {("NSE_FNO", "44165"): 101.5} and oid == "123" and st == {"status": "TRADED", "avg": 94.95, "qty": 65}
    import json
    buy, stop = json.loads(seen[1][2]), json.loads(seen[2][2])
    assert (buy["orderType"], buy["price"], buy["triggerPrice"], buy["productType"], buy["quantity"]) == ("LIMIT", 95.0, 0, "INTRADAY", 65)
    assert (stop["orderType"], stop["price"], stop["triggerPrice"], stop["transactionType"]) == ("STOP_LOSS_MARKET", 0, 95.0, "SELL")
    assert json.loads(seen[0][2]) == {"NSE_FNO": [44165]} and seen[-1][0] == "DELETE"


def test_settings_api_needs_LIVE_typed_for_real_orders_and_the_generic_endpoint_cannot_bypass_it(monkeypatch):
    from fastapi import HTTPException
    from app import config, main
    monkeypatch.setattr(config, "save", lambda s: None)
    monkeypatch.setattr(main.settings, "options", optrade.validate({}, optrade.DEFAULT_OPTIONS))
    with pytest.raises(HTTPException):
        run(main.put_option_settings({"markets": {"NIFTY": {"mode": "live"}}}, s={}))
    assert main.settings.options["markets"]["NIFTY"]["mode"] == "off"
    out = run(main.put_option_settings({"markets": {"NIFTY": {"mode": "live", "lots": 2}}, "confirm_live": "LIVE"}, s={}))
    assert out["markets"]["NIFTY"] == {"mode": "live", "lots": 2}
    run(main.put_settings({"options": {"markets": {"SENSEX": {"mode": "live"}}}}, s={}))
    assert main.settings.options["markets"]["SENSEX"]["mode"] == "off"


def test_quote_requests_are_spaced_so_dhan_does_not_answer_429(monkeypatch):
    import time
    from app.brokers import dhan
    times = []

    def handler(req):
        times.append(time.monotonic())
        return httpx.Response(200, json={"data": {"NSE_FNO": {"1": {"last_price": 5.0}}}})
    real = httpx.AsyncClient
    monkeypatch.setattr(dhan.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(dhan, "QUOTE_GAP", 0.2)

    async def go():
        await asyncio.gather(dhan.ltp("C", "t", {("NSE_FNO", "1")}), dhan.ltp("C", "t", {("NSE_FNO", "1")}))
    asyncio.run(go())
    assert len(times) == 2 and times[1] - times[0] >= 0.19


def test_a_signal_blocked_for_poor_data_is_not_entered():
    tr, _ = trader()
    io = FakeIO()
    blocked = sig()
    blocked["NIFTY"]["signals"][0]["blocked"] = "market feed stale"
    run(tr.step(CFG, blocked, io, NOW, 300))
    assert tr.trades == {}
    run(tr.step(CFG, sig(), io, NOW + 5, 300))                                         # the same signal without the block is entered
    assert len(tr.trades) == 1
