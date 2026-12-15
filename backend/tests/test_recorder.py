import struct
from app.recorder import Recorder, build_history


def full(sec, ltp, vol, bid, ask, oi=5):
    m = bytearray(162)
    struct.pack_into("<BhBi", m, 0, 8, 162, 2, sec)
    struct.pack_into("<fhifi", m, 8, ltp, 1, 0, ltp, vol)
    struct.pack_into("<i", m, 34, oi)
    struct.pack_into("<iihhff", m, 62, 30, 20, 1, 1, bid, ask)
    return bytes(m)


def test_records_volume_increases_per_instrument():
    r = Recorder()
    r.info = {s: {"ticks": 0, "last": None} for s in ("11", "22")}
    r.on_packet(full(11, 100, 1000, 99, 100), 1.0)   # baseline only
    r.on_packet(full(22, 500, 50, 499, 500), 1.1)    # other instrument, own baseline
    r.on_packet(full(11, 101, 1004, 100, 101), 2.0)  # 4 traded, quote is the earlier one (99/100)
    r.on_packet(full(11, 101, 1004, 100, 101), 3.0)  # depth-only update
    r.on_packet(full(11, 101, 1002, 100, 101), 4.0)  # out of order
    r.on_packet(full(11, 102, 1005, 101, 102), 5.0)  # 1 traded
    r.on_packet(full(11, 102, 3, 101, 102), 6.0)     # new session: cumulative volume restarted
    r.on_packet(full(33, 1, 9, 1, 2), 7.0)           # not subscribed
    assert [(x[0], x[3], x[4], x[5]) for x in r.buf] == [("11", 4, 99, 100), ("11", 1, 100, 101), ("11", 3, 101, 102)]


def test_history_rebuilds_any_timeframe():
    t = 1_700_000_100 - 1_700_000_100 % 900
    ticks = [(t + 1, 100.0, 5, 99.0, 100.0), (t + 70, 99.0, 2, 99.0, 100.0), (t + 310, 103.0, 4, 102.0, 103.0)]
    five = build_history(ticks, 300, 1.0, 3, 0)
    assert [(b["o"], b["h"], b["l"], b["c"], b["volume"], b["delta"]) for b in five["bars"]] == [(100, 100, 99, 99, 7, 3), (103, 103, 103, 103, 4, 4)]
    assert len(build_history(ticks, 60, 1.0, 3, 0)["bars"]) == 3
    assert five["summary"]["volume"] == 11 and five["summary"]["empty_minutes"] == 3
    assert build_history([], 300, 1.0, 3, 0) == {"bars": [], "summary": None}
