from datetime import datetime, timezone
from app.chain import chain_rows, market_open
from app.main import auto_start_day


def at(text):  # IST wall clock -> epoch
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc).timestamp() - 19800


def test_chain_rows():
    ce = {"last_price": 120.5, "oi": 5000, "previous_oi": 4000, "volume": 900, "implied_volatility": 12.1,
          "greeks": {"delta": 0.5}, "top_bid_price": 120, "top_ask_price": 121, "top_bid_quantity": 75, "top_ask_quantity": 150}
    data = {"last_price": 25000.0, "oc": {"25000.000000": {"ce": ce, "pe": {"oi": 0, "volume": 0}}}}
    assert chain_rows(data, 1.0, "NIFTY", "2026-12-17") == [("NIFTY", 1.0, "2026-12-17", 25000.0, "CE", 25000.0, 120.5, 5000, 4000, 900, 12.1, 0.5, 120, 121, 75, 150)]


def test_hours():
    assert market_open(at("2026-12-15 09:15")) and market_open(at("2026-12-15 15:30"))
    assert not market_open(at("2026-12-15 09:14")) and not market_open(at("2026-12-19 11:00"))  # Saturday


def test_auto_start_window():
    assert auto_start_day(at("2026-12-15 08:59"), "NIFTY") is None
    assert auto_start_day(at("2026-12-15 09:00"), "NIFTY") == "2026-12-15"
    assert auto_start_day(at("2026-12-15 15:30"), "NIFTY") is None
    assert auto_start_day(at("2026-12-15 19:00"), "CRUDEOIL") == "2026-12-15"
    assert auto_start_day(at("2026-12-19 11:00"), "NIFTY") is None  # Saturday


def test_engine_feed_shares_the_recorders_connection_and_follows_logins(monkeypatch):
    import asyncio
    from app import main

    async def go():
        calls = []

        async def own(client_id, token, sec, segment, emit):
            calls.append((token, sec))
            await asyncio.sleep(60)
        monkeypatch.setattr(main.dhan_feed, "run", own)
        monkeypatch.setattr(main, "engine", type("E", (), {"running": True, "simulated": False, "on_event": staticmethod(lambda ev: None)})())
        monkeypatch.setitem(main.settings.inst, "dhan_security_id", "11")
        monkeypatch.setattr(main.recorder, "info", {"11": {}})
        t = main.launch_feed({"client_id": "c", "token": "old"})  # the recorder covers it: no connection of its own
        await asyncio.sleep(0.01)
        assert calls == [] and main.recorder._listeners["11"]
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)
        monkeypatch.setattr(main.recorder, "info", {})
        monkeypatch.setattr(main, "feed_task", main.launch_feed({"client_id": "c", "token": "old"}))
        await asyncio.sleep(0.01)
        main.refresh_feed({"client_id": "c", "token": "new"})  # new login: its own connection restarts with the new token
        await asyncio.sleep(0.01)
        main.feed_task.cancel()
        return calls
    assert asyncio.run(go()) == [("old", "11"), ("new", "11")]
