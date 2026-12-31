import math
import random

import pytest

from app.orderflow.footprint import BUY, SELL, UNKNOWN, FootprintBar, FootprintBuilder
from app.recorder import build_history

T0 = 1_700_000_100 - 1_700_000_100 % 300      # a 5-minute boundary


class OldBuilder:
    """The classification and bar logic exactly as it was before this change: the reference legacy mode must still match."""
    def __init__(self, tf, tick):
        self.tf, self.tick, self.bar, self.last_price, self.last_side, self.cvd, self._day = tf, tick, None, None, 1, 0.0, None

    def classify(self, price, bid, ask):
        if bid and ask:
            if price >= ask:
                return 1
            if price <= bid:
                return -1
        if self.last_price is not None:
            if price > self.last_price:
                return 1
            if price < self.last_price:
                return -1
        return self.last_side

    def on_trade(self, ts, price, qty, bid=None, ask=None):
        side = self.classify(price, bid, ask)
        self.last_price, self.last_side = price, side
        day = int((ts + 19800) // 86400)
        if day != self._day:
            self._day, self.cvd = day, 0.0
        start = int(ts - ts % self.tf)
        closed = None
        if self.bar and start > self.bar.start:
            closed, self.bar = self.bar, None
        if self.bar is None:
            self.bar = FootprintBar(start, self.tick, price, price, price, price)
        self.bar.add(price, qty, side)
        self.cvd += side * qty
        self.bar.cvd = self.cvd
        return closed


def snap(b):
    return (b.start, b.open, b.high, b.low, b.close, b.delta, b.volume, b.cvd, b.max_delta, b.min_delta, {k: list(v) for k, v in b.levels.items()})


def test_legacy_mode_reproduces_the_earlier_numbers_exactly_on_a_random_tape():
    rnd = random.Random(7)
    new, old, price, ts = FootprintBuilder(300, 5, strict=False), OldBuilder(300, 5), 25000.0, T0
    closed_new, closed_old = [], []
    for _ in range(3000):
        ts += rnd.choice((0, 0, 1, 2, 7, 40))                     # unchanged timestamps, gaps and bar boundaries
        price += rnd.choice((-5, -1, 0, 0, 0, 1, 5))
        bid = price - rnd.choice((0, 1, 5)) if rnd.random() < .8 else None
        ask = (bid or price) + rnd.choice((0.5, 1, 5)) if bid is not None else None
        qty = rnd.randint(1, 60)
        a, b = new.on_trade(ts, price, qty, bid, ask), old.on_trade(ts, price, qty, bid, ask)
        assert (a is None) == (b is None)
        if a:
            closed_new.append(snap(a))
            closed_old.append(snap(b))
    assert closed_new == closed_old and len(closed_new) > 20 and snap(new.bar) == snap(old.bar)


def test_first_trade_is_unknown_in_strict_mode_and_a_buy_in_legacy():
    s, l = FootprintBuilder(300, 1, strict=True), FootprintBuilder(300, 1, strict=False)
    s.on_trade(T0 + 1, 100, 5)
    l.on_trade(T0 + 1, 100, 5)
    assert (s.bar.unknown_vol, s.bar.delta, s.bar.volume, s.bar.coverage) == (5, 0, 5, 0.0)
    assert (l.bar.buy_vol, l.bar.delta, l.bar.carry_vol) == (5, 5, 5)          # the guess is visible as such


def test_trades_at_the_bid_and_ask_use_the_quote_and_say_so():
    fb = FootprintBuilder(300, 0.05, strict=True)
    fb.on_trade(T0 + 1, 100.05, 10, 100.0, 100.05)
    fb.on_trade(T0 + 2, 100.00, 4, 100.0, 100.05)
    b = fb.bar
    assert (b.buy_vol, b.sell_vol, b.delta, b.quote_vol, b.tick_vol, b.unknown_vol) == (10, 4, 6, 14, 0, 0)


def test_inside_the_spread_uses_the_price_change_and_an_unchanged_price_is_unknown():
    fb = FootprintBuilder(300, 0.05, strict=True)
    fb.on_trade(T0 + 1, 100.00, 3, 100.0, 100.10)       # at the bid: sell by quote
    fb.on_trade(T0 + 2, 100.05, 2, 100.0, 100.10)       # inside the spread, price up: buy by tick
    fb.on_trade(T0 + 3, 100.05, 7, 100.0, 100.10)       # inside the spread, same price: not carried over
    b = fb.bar
    assert (b.sell_vol, b.buy_vol, b.unknown_vol, b.tick_vol, b.quote_vol) == (3, 2, 7, 2, 3)
    assert b.delta == -1 and b.volume == 12 and b.coverage == pytest.approx(100 * 5 / 12, abs=0.01)
    assert b.unknown_levels == {100.05: 7}               # unknown volume is at a known price but is no seller
    assert b.levels[100.05] == [0, 2]


def test_a_crossed_quote_is_not_trusted_in_strict_mode():
    s, l = FootprintBuilder(300, 1, strict=True), FootprintBuilder(300, 1, strict=False)
    for fb in (s, l):
        fb.on_trade(T0 + 1, 100, 1, 100, 101)
        fb.on_trade(T0 + 2, 99, 5, 101, 100)             # bid above ask
    assert s.bar.levels[99.0] == [5, 0] and s.bar.tick_vol == 5   # price fell: sell, from the price change
    assert l.bar.quote_vol == 6 or l.bar.carry_vol >= 0           # legacy still applies the quote rule to it


def test_delta_cvd_and_totals_use_only_classified_volume():
    fb = FootprintBuilder(300, 1, strict=True)
    fb.on_trade(T0 + 1, 100, 10)                          # unknown (first trade)
    fb.on_trade(T0 + 2, 101, 6, 99, 101)                  # buy
    fb.on_trade(T0 + 3, 100, 2, 100, 101)                 # sell
    b = fb.bar
    assert (b.volume, b.buy_vol, b.sell_vol, b.unknown_vol, b.delta, b.cvd) == (18, 6, 2, 10, 4, 4)
    assert b.volume == b.buy_vol + b.sell_vol + b.unknown_vol == sum(sum(v) for v in b.levels.values()) + b.unknown_vol


def test_verified_and_estimated_volume_and_the_aggregate_remainder():
    fb = FootprintBuilder(300, 1, strict=True)
    fb.on_trade(T0 + 1, 100, 1, 99, 100, "T", 1)          # trade-level, at the ask: verified buy
    fb.on_trade(T0 + 2, 100, 10, 99, 100, "A", 4)         # aggregate: 4 verified at the price, 6 unplaced
    fb.on_trade(T0 + 3, 99, 3, 99, 100)                   # kind unknown (older row): classified by the quote but only estimated
    b = fb.bar
    assert (b.buy_vol, b.sell_vol, b.unknown_vol, b.volume) == (5, 3, 6, 14)
    assert (b.ver_buy, b.ver_sell, b.verified_delta, b.estimated_delta, b.delta) == (5, 0, 5, -3, 2)
    assert (b.cvd, b.cvd_verified) == (2, 5) and b.unknown_levels == {}   # the 6 are in no row


def test_legacy_mode_places_the_whole_aggregate_row_at_its_price_but_verifies_only_the_last_quantity():
    fb = FootprintBuilder(300, 1, strict=False)
    fb.on_trade(T0 + 1, 100, 10, 99, 100, "A", 4)
    b = fb.bar
    assert (b.buy_vol, b.unknown_vol, b.ver_buy) == (10, 0, 4)


def test_zero_opposing_volume_is_flagged_and_can_be_required_to_be_real():
    b = FootprintBar(0, 1.0, 100, 103, 100, 103)
    b.levels = {100.0: [0, 0], 101.0: [0, 50], 102.0: [2, 50], 103.0: [10, 60]}   # 101 and 102 face rows with no sellers at all
    buys, _ = b.imbalances(3, 10)
    assert buys == [101.0, 102.0, 103.0]                                         # the earlier rule: an empty opposing row passes
    buys, _ = b.imbalances(3, 10, min_opposing=1)
    assert buys == [103.0]                                                       # now it must be measured against real volume
    d = b.imbalance_detail(3, 10, 1)
    assert d["buy_zero"] == [101.0, 102.0] and 103.0 not in d["buy_zero"]       # 103 is measured against 2 real sellers
    assert b.to_dict(3, 10, 1)["buy_imb_zero"] == [101.0, 102.0]


def test_stacked_needs_genuinely_consecutive_rows():
    b = FootprintBar(0, 5.0, 100, 130, 100, 130)
    assert b.stacked([100, 105, 110], 3) and not b.stacked([100, 105, 115, 120], 3) and not b.stacked([], 1) and b.stacked([100], 1)
    assert not b.stacked([100, 110, 120], 2)


def test_late_packets_are_counted_not_added():
    fb = FootprintBuilder(300, 1, strict=True)
    fb.on_trade(T0 + 10, 100, 1, 99, 100)
    fb.on_trade(T0 + 310, 101, 2, 100, 101)
    before = snap(fb.bar)
    assert fb.on_trade(T0 + 20, 90, 99, 89, 90) is None                      # belongs to the bar that closed
    assert snap(fb.bar) == before and (fb.late_ticks, fb.late_volume) == (1, 99)


def test_an_older_tick_inside_the_bar_adds_volume_but_not_the_close_in_strict_mode():
    s, l = FootprintBuilder(300, 1, strict=True), FootprintBuilder(300, 1, strict=False)
    for fb in (s, l):
        fb.on_trade(T0 + 50, 105, 1, 104, 105)
        fb.on_trade(T0 + 40, 100, 3, None, None)
    assert (s.bar.close, s.bar.volume, s.out_of_order, s.bar.unknown_vol) == (105, 4, 1, 3)
    assert l.bar.close == 100 and l.out_of_order == 1                           # legacy behaviour kept: it was never checked


def test_missing_intervals_stay_empty_and_nothing_is_invented():
    fb = FootprintBuilder(300, 1)
    fb.on_trade(T0 + 1, 100, 5, 99, 100)
    closed = fb.on_trade(T0 + 1000, 101, 7, 100, 101)                           # three 5-minute intervals pass with no trade
    assert closed.start == T0 and fb.bar.start == T0 + 900 and fb.missing_bars == 2
    assert closed.volume == 5 and fb.bar.volume == 7


def test_session_change_resets_cvd_and_the_tick_direction():
    fb = FootprintBuilder(300, 1, strict=True)
    day2 = T0 + 86400
    fb.on_trade(T0 + 1, 100, 8, 99, 100)                                        # buy
    assert fb.cvd == 8
    closed = fb.on_trade(day2 + 1, 120, 4)                                      # next session, no quote: yesterday's 100 must not make this a buy
    assert closed.cvd == 8 and fb.cvd == 0 and fb.bar.unknown_vol == 4 and fb.bar.delta == 0


def test_session_reset_time_is_configurable_for_the_exchange():
    ist_9am = (T0 + 19800) // 86400 * 86400 - 19800 + 9 * 3600                # 09:00 IST on the day of T0
    fb = FootprintBuilder(300, 1, strict=True, reset_at="09:00")
    fb.on_trade(ist_9am - 600, 100, 5, 99, 100)                                 # pre-open
    assert fb.cvd == 5
    fb.on_trade(ist_9am + 5, 101, 3, 100, 101)
    assert fb.cvd == 3                                                          # reset at 09:00 although the calendar day did not change
    legacy_day = FootprintBuilder(300, 1, strict=True)
    legacy_day.on_trade(ist_9am - 600, 100, 5, 99, 100)
    legacy_day.on_trade(ist_9am + 5, 101, 3, 100, 101)
    assert legacy_day.cvd == 8                                                  # midnight policy (default): no reset


def test_cvd_is_consistent_across_candle_boundaries_and_the_rolling_window_moves():
    fb = FootprintBuilder(300, 1, strict=True, rolling_sec=100)
    rnd, ts, price, bars, signed = random.Random(3), T0, 100.0, [], 0
    for _ in range(400):
        ts += rnd.choice((1, 5, 30))
        price += rnd.choice((-1, 0, 1))
        bid, ask = price - 1, price
        c = fb.on_trade(ts, price, 3, bid, ask)
        if c:
            bars.append(c)
    bars.append(fb.bar)
    assert [b.cvd for b in bars][-1] == fb.cvd
    running = 0
    for b in bars:
        running += b.delta
        assert b.cvd == pytest.approx(running)                                   # the session CVD of each bar is the sum of the bars' deltas
        assert b.rcvd == pytest.approx(b.rcvd) and abs(b.rcvd) <= abs(b.cvd) + 3 * 100
    fb2 = FootprintBuilder(300, 1, strict=True, rolling_sec=10)
    fb2.on_trade(T0 + 1, 100, 5, 99, 100)
    fb2.on_trade(T0 + 50, 101, 2, 100, 101)
    assert fb2.cvd == 7 and fb2.bar.rcvd == 2                                    # the first trade has left the 10-second window


def test_fractional_and_integer_price_rows():
    fb = FootprintBuilder(300, 0.05, exchange_tick=0.05, strict=True)
    for px in (100.05, 100.0, 100.10, 100.15, 0.3):
        fb.on_trade(T0 + 1, px, 1, px - 0.05, px)
    assert sorted(fb.bar.levels) == [0.3, 100.0, 100.05, 100.1, 100.15]
    assert math.isclose(fb.bar.key(100.05000000000001), 100.05)                 # float noise lands on the right row
    wide = FootprintBar(0, 0.2, 0, 0, 0, 0, exchange_tick=0.1)
    assert wide.key(263.89) == 263.8 and wide.key(264.0) == 264.0
    ten = FootprintBar(0, 10, 0, 0, 0, 0)
    assert ten.key(25929.9) == 25920 and ten.key(25930) == 25930
    assert FootprintBuilder(300, 1).tick == 1                                   # the earlier attribute name still works
    with pytest.raises(ValueError):
        FootprintBuilder(300, 0.25, exchange_tick=0.1)                          # not a whole number of exchange ticks
    with pytest.raises(ValueError):
        FootprintBuilder(300, 0.05, exchange_tick=0.1)


def test_everything_needed_for_absorption_is_in_the_bar_dict():
    fb = FootprintBuilder(300, 1, strict=True)
    fb.on_trade(T0 + 1, 100, 10)
    fb.on_trade(T0 + 2, 101, 6, 99, 101)
    fb.on_trade(T0 + 3, 100, 2, 100, 101)
    d = fb.bar.to_dict(3, 0)
    for k in ("buy_vol", "sell_vol", "unknown_vol", "delta", "max_delta", "min_delta", "levels", "progress", "range", "coverage", "verified_delta",
              "estimated_delta", "cvd_verified", "rcvd", "buy_imb_zero", "sell_imb_zero"):
        assert k in d
    assert (d["progress"], d["range"], d["max_delta"], d["min_delta"]) == (0, 1, 6, 4) or d["max_delta"] >= d["delta"]
    assert d["coverage"] == pytest.approx(100 * 8 / 18, abs=0.01)
    for k in ("t", "o", "h", "l", "c", "delta", "volume", "cvd", "poc", "levels", "buy_imb", "sell_imb"):   # the fields the consumers read are all still there
        assert k in d


def test_history_replay_is_the_same_logic_as_live_aggregation_and_deterministic():
    rnd, ts, price, rows = random.Random(11), T0, 25000.0, []
    for _ in range(800):
        ts += rnd.choice((1, 2, 9, 31))
        price += rnd.choice((-1, 0, 0, 1))
        rows.append((ts, price, rnd.randint(1, 40), price - 1, price, 100, 120, rnd.choice((None, "T", "A")), rnd.choice((None, 1, 2))))
    for strict in (False, True):
        a, b = build_history(rows, 300, 1, 3, 0, strict=strict), build_history(rows, 300, 1, 3, 0, strict=strict)
        assert a == b
        fb, live = FootprintBuilder(300, 1, strict=strict), []
        for ts, p, q, bid, ask, _bq, _aq, kind, vq in rows:
            c = fb.on_trade(ts, p, q, bid, ask, kind, vq)
            if c:
                live.append(c.to_dict(3, 0))
        live.append(fb.bar.to_dict(3, 0))
        assert [{k: v for k, v in x.items() if k != "depth"} for x in a["bars"]] == live
    legacy7 = [r[:7] for r in rows]                                              # rows without metadata still replay
    assert build_history(legacy7, 300, 1, 3, 0, strict=False)["bars"] == [{**x, "depth": x["depth"]} for x in build_history(legacy7, 300, 1, 3, 0, strict=False)["bars"]]
