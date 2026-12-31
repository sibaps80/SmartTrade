"""Signal management around auction.run (evaluate_bar and run are untouched).

* strategy   every signal is tagged with the strategy family that produced it (derived from its setup name).
* id         a deterministic id (security, candle, side, strategy): the same signal seen again by the next 30-second scan has the
             same id, so it is one signal however often the day is replayed.
* status     auction.run only ever evaluates closed candles, so its signals are "confirmed". With PROVISIONAL on, the candle that
             is still forming is evaluated too (same rules, partial candle); those are "provisional", kept apart from the confirmed
             list, and withdrawn if the candle closes without producing the same signal.
* gate       with GATE on, a signal is blocked (`blocked` = the reason) when the data behind it was poor at the moment it was first
             confirmed: the feed was stale, or too little of the signal candle's volume had a known side. A blocked signal is still
             shown; option trading skips it. The decision is made once and kept.
Flags (environment, off by default): SIGNAL_GATE, SIGNAL_PROVISIONAL. Ids, strategy tags and status are always added.
"""
from __future__ import annotations

import os

GATE = os.environ.get("SIGNAL_GATE", "off").lower() == "on"
PROVISIONAL = os.environ.get("SIGNAL_PROVISIONAL", "off").lower() == "on"
MIN_COVERAGE = float(os.environ.get("SIGNAL_MIN_COVERAGE", "90"))   # percent of the signal candle's volume whose side is known

STRATEGIES = (("breakout", "breakout"), ("continuation", "continuation"), ("absorption", "absorption"), ("exhaustion", "absorption"),
              ("delta divergence", "delta_reversal"), ("trapped", "failed_auction"))


def strategy_of(setup: str) -> str:
    return next((s for key, s in STRATEGIES if setup.startswith(key)), "other")


def signal_id(security_id: str, x: dict) -> str:
    return f"{security_id}-{int(x['t'])}-{'B' if x['side'] > 0 else 'S'}-{strategy_of(x['setup'])}"


def block_reason(stale: bool, coverage: float | None, min_coverage: float = MIN_COVERAGE) -> str | None:
    if stale:
        return "market feed stale"
    if coverage is not None and coverage < min_coverage:
        return f"only {coverage:.0f}% of the candle's volume has a known side"
    return None


def provisional(bars: list[dict], tf: int, now: float, runner) -> list[dict]:
    """Signals the still-forming candle would give if it closed as it is now. runner(now) is auction.run for these bars with that `now`."""
    if not bars or bars[-1]["t"] + tf <= now:
        return []
    return [x for x in runner(bars[-1]["t"] + tf + 1) if x["t"] == bars[-1]["t"]]


class SignalBook:
    """Remembers every signal id: stops one signal from being announced twice and tracks provisional -> confirmed / withdrawn."""

    def __init__(self):
        self.seen: dict[str, dict] = {}

    def update(self, security_id: str, confirmed: list[dict], prov: list[dict], now: float, gate=None) -> list[tuple[str, str]]:
        """Tags the signals in place and returns the events [(kind, id)]: new_provisional, confirmed, withdrawn."""
        events, live = [], set()
        for x in confirmed:
            x["id"], x["strategy"], x["status"] = signal_id(security_id, x), strategy_of(x["setup"]), "confirmed"
            rec = self.seen.get(x["id"])
            if rec is None or rec["status"] != "confirmed":
                reason = gate(x) if gate else None
                self.seen[x["id"]] = {"status": "confirmed", "first": rec["first"] if rec else now, "confirmed": now, "blocked": reason, "sec": security_id}
                events.append(("confirmed", x["id"]))
            if self.seen[x["id"]]["blocked"]:
                x["blocked"] = self.seen[x["id"]]["blocked"]
        for x in prov:
            x["id"], x["strategy"], x["status"] = signal_id(security_id, x), strategy_of(x["setup"]), "provisional"
            live.add(x["id"])
            if x["id"] not in self.seen:
                self.seen[x["id"]] = {"status": "provisional", "first": now, "confirmed": None, "blocked": None, "sec": security_id}
                events.append(("new_provisional", x["id"]))
        for i, rec in self.seen.items():   # a provisional signal that is neither still forming nor confirmed is gone
            if rec["sec"] == security_id and rec["status"] == "provisional" and i not in live:
                rec["status"] = "withdrawn"
                events.append(("withdrawn", i))
        return events


BOOK = SignalBook()   # the scan loop's memory
