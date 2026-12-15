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
