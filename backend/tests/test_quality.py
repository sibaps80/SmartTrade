import struct
from datetime import datetime, timedelta, timezone

from app import quality
from app.quality import FeedQuality, PACKET_AGGREGATE, TRADE_LEVEL, classify_packet, market_open, straddles
from app.recorder import Recorder

IST = timezone(timedelta(hours=5, minutes=30))


def packet(sec, ltp, vol, bid, ask, ltq=1, ltt=0):
    m = bytearray(162)
    struct.pack_into("<BhBi", m, 0, 8, 162, 2, sec)
    struct.pack_into("<fhifi", m, 8, ltp, ltq, ltt, ltp, vol)
    struct.pack_into("<i", m, 34, 5)
    struct.pack_into("<iihhff", m, 62, 30, 20, 1, 1, bid, ask)
    return bytes(m)


def test_a_row_is_trade_level_only_when_the_volume_is_the_last_traded_quantity():
    assert classify_packet(5, 5) == (TRADE_LEVEL, 5, 100)
    assert classify_packet(10, 4) == (PACKET_AGGREGATE, 4, 40)       # 4 known at the price, 6 at unknown prices
    assert classify_packet(10, 0) == (PACKET_AGGREGATE, 0, 0)        # no last quantity: nothing can be claimed
    assert classify_packet(3, 8) == (PACKET_AGGREGATE, 0, 0)         # last quantity larger than the increase: inconsistent, claim nothing


def test_aggregate_volume_is_not_given_to_a_candle_without_timestamps():
    assert not straddles(100.0, 200.0, 300)       # both inside the 0-300 candle
    assert straddles(290.0, 310.0, 300)           # the packet window crosses a boundary
    assert straddles(None, 310.0, 300)            # unknown start: cannot be placed


def test_duplicates_disorder_and_gaps_are_counted():
    q = FeedQuality()
    b = (100.0, 101.0)
    q.observe("1", 1.0, 1000, 100.0, 50, 1, b)
    assert q.observe("1", 2.0, 1000, 100.0, 50, 1, b)["duplicate"]                 # identical packet again
    assert q.observe("1", 3.0, 999, 100.0, 51, 1, b)["out_of_order"]               # exchange time went backwards
    assert q.observe("1", 4.0, 1001, 100.0, 49, 1, b)["out_of_order"]              # cumulative volume went down (not a restart)
    assert not q.observe("1", 5.0, 1002, 100.0, 5, 1, b)["out_of_order"]           # volume restarted from near zero: a new session
    gap = q.observe("1", 5.0 + 100, 1003, 100.0, 9, 1, b)
    assert gap["gap"] and gap["prev_ts"] == 5.0
    assert not q.observe("1", 106.0, 1004, 100.0, 10, 1, b, live=False)["gap"]
    assert q.observe("1", 300.0, 1005, 100.0, 11, 1, b, live=False)["gap"] is False   # outside market hours: silence is normal
    r = q.report("1")
    assert (r["duplicates"], r["out_of_order"], r["gaps"], r["longest_gap"]) == (1, 2, 1, 100.0)


def test_a_new_connection_does_not_count_the_silence_or_lower_volume_as_faults():
    q = FeedQuality()
    q.observe("1", 1.0, 0, 100.0, 5000, 1, (1, 2))
    q.reconnect()
    out = q.observe("1", 900.0, 0, 100.0, 10, 1, (1, 2))
    assert not out["gap"] and not out["out_of_order"] and out["prev_ts"] is None


def test_market_hours_and_stale_feed():
    mon_open = datetime(2026, 12, 28, 10, 0, tzinfo=IST).timestamp()      # a Monday
    assert market_open("NIFTY", mon_open) and not market_open("NIFTY", mon_open - 3 * 3600)
    assert not market_open("NIFTY", datetime(2026, 12, 27, 10, 0, tzinfo=IST).timestamp())   # Sunday
    assert not market_open("UNKNOWN", mon_open)
    q = FeedQuality()
    for i in range(10):
        q.observe("1", mon_open + i, 0, 100.0, i, 1, (1, 2))                # a packet a second: usual gap 1 s -> limit is the 15 s floor
    assert not q.stale("1", "NIFTY", mon_open + 12)
    assert q.stale("1", "NIFTY", mon_open + 30)
    assert not q.stale("1", "NIFTY", mon_open - 6 * 3600)                    # silence before the open is not stale
    assert not q.stale("9", "NIFTY", mon_open + 30)                          # never seen


def test_recorder_keeps_what_each_row_can_claim_and_the_old_columns_unchanged():
    r = Recorder()
    r.info = {"11": {"underlying": "NIFTY", "ticks": 0, "last": None}}
    r.on_packet(packet(11, 100, 1000, 99, 100, ltq=1, ltt=500), 1.0)             # baseline: no row
    r.on_packet(packet(11, 101, 1004, 100, 101, ltq=4, ltt=501), 2.0)            # 4 traded and the last quantity is 4: one trade
    r.on_packet(packet(11, 101, 1004, 100, 101, ltq=4, ltt=501), 3.0)            # same packet again: no volume, no row
    r.on_packet(packet(11, 102, 1010, 101, 102, ltq=2, ltt=503), 4.0)            # 6 traded, 2 at the price: several trades
    a, b = r.buf
    assert (a[0], a[2], a[3]) == ("11", 101.0, 4) and (b[2], b[3]) == (102.0, 6)  # volume accounting is exactly as before
    kind, vq, conf, exch, seq, cum, prev = a[9:]
    assert (kind, vq, conf, exch, seq, cum, prev) == (TRADE_LEVEL, 4, 100, 501, 2, 1004, 1.0)
    assert b[9:] == (PACKET_AGGREGATE, 2, 33, 503, 4, 1010, 3.0)                  # prev_ts is the previous PACKET (3.0), not the previous row
    assert len(a) == 16 and r.q.report("11")["duplicates"] == 1
    st = r.status()["instruments"][0]["quality"]
    assert st["packets"] == 4 and st["duplicates"] == 1 and isinstance(st["stale"], bool)   # stale itself depends on the real clock: tested above with fixed times


def test_the_quality_columns_can_be_switched_off(monkeypatch):
    from app import recorder
    monkeypatch.setattr(recorder, "TICK_META", False)
    r = Recorder()
    r.info = {"11": {"underlying": "NIFTY", "ticks": 0, "last": None}}
    r.on_packet(packet(11, 100, 1000, 99, 100), 1.0)
    r.on_packet(packet(11, 101, 1004, 100, 101), 2.0)
    assert r.buf[0][9:] == (None,) * 7 and r.buf[0][3] == 4
