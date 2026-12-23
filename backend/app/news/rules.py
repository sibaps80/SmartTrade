"""News rules (no model): which markets an article is about, what kind of event it is, how much it matters, and which articles
report the same event. The score says how much attention the news deserves, not which way the market will move."""
import re

INSTRUMENTS = {
    "NIFTY": r"\bnifty\b|\bsensex\b|dalal street|(?:stock|share|equity) markets?|indian (?:equit|market|stock)|\bfii\b|\bfpi\b|\bdii\b|\brbi\b|reserve bank of india|repo rate|\brupee\b|\bsebi\b|\bfomc\b|federal reserve|\bfed\b|us inflation|\bcpi\b|markets? (?:snap|rall|tumbl|crash|surge|slide|sink|jump|end|open)",
    "BANKNIFTY": r"bank ?nifty|\bbanking\b|\bbanks?\b|hdfc bank|icici bank|\bsbi\b(?! securities| mutual| general| life| card)|axis bank|kotak|\bnpa\b|\bnbfc\b|credit growth|repo rate|\brbi\b|reserve bank of india",
    "CRUDEOIL": r"\bcrude\b|\bbrent\b|\bwti\b|\bopec\+?|petroleum|\bbarrels?\b|refiner\w+|hormuz|oil (?:prices?|markets?|output|supply|demand|stocks|inventor\w+|production|exports?|imports?)",
    "NATURALGAS": r"natural gas|nat[- ]?gas|\blng\b|henry hub|gas (?:storage|prices?|pipeline)|liquefied natural",
}
# (event type, how much it matters 0-100, pattern): the most significant match wins
EVENTS = [
    ("FED_RATE", 85, r"\bfomc\b|(?:fed|federal reserve)\W+(?:\w+\W+){0,3}(?:rate|holds|cuts?|hikes?|decision|chair|minutes)|interest rate decision|rate (?:cut|hike)"),
    ("RBI_POLICY", 85, r"repo rate|monetary policy committee|\bmpc\b|rbi (?:policy|governor|cuts?|hikes?|holds?)"),
    ("OPEC_DECISION", 85, r"\bopec\+?"),
    ("SUPPLY_DISRUPTION", 80, r"\boutage|disruption|blockade|shutdown|force majeure|supply (?:cut|loss)|hormuz"),
    ("INVENTORY", 75, r"inventor(?:y|ies)|stockpiles?|crude (?:draw|build)"),
    ("STORAGE", 75, r"storage (?:report|injection|withdrawal|build|draw|level)|injections?\b|withdrawals?\b"),
    ("GEOPOLITICAL", 70, r"\bwar\b|missile|(?:drone|military|terror) attack|ceasefire|sanctions?|\biran\b|israel|russia|ukraine|houthi|tensions?"),
    ("INFLATION", 70, r"inflation|\bcpi\b|\bwpi\b|\bpce\b"),
    ("WEATHER", 65, r"cold snap|heat ?wave|polar vortex|hurricane|freeze|weather forecast|temperatures?|heating demand|winter storm"),
    ("GDP", 60, r"\bgdp\b|economic growth"),
    ("FLOWS", 60, r"\bfii\b|\bfpi\b|\bdii\b|foreign (?:portfolio|institutional) investors?|net (?:buyers|sellers)"),
    ("LNG", 45, r"\blng\b|liquefied natural gas"),
    ("GOVT_POLICY", 55, r"\bbudget\b|\bgst\b|\btariffs?\b|\bcabinet\b|government (?:approves|announces|policy)"),
    ("BOND_YIELD", 55, r"\byields?\b"),
    ("PRODUCTION", 55, r"production|\boutput\b|rig count|shale"),
    ("PIPELINE", 55, r"pipeline"),
    ("BANKING", 50, r"\bbanks?\b|\bnpa\b|\bnbfc\b|credit growth"),
    ("CURRENCY", 50, r"\brupee\b|dollar index|forex"),
    ("DEMAND", 50, r"\bdemand\b"),
    ("REFINERY", 50, r"refiner\w+|refining"),
    ("EARNINGS", 45, r"earnings|quarterly results|net profit|\bq[1-4]\b"),
]
_I = {k: re.compile(v, re.I) for k, v in INSTRUMENTS.items()}
_E = [(k, w, re.compile(p, re.I)) for k, w, p in EVENTS]
STOP = set("the a an of to in on for and or at by with as is are was were be been it its this that from after before over into new says say said has have had will may could would than more most us".split())


def tag(title: str) -> tuple[list[str], str, int]:
    """(instruments, event type, significance), from the headline only: some feeds (Zerodha Pulse) put several stories in one summary.
    Nothing is tagged when the headline has no instrument keyword."""
    text = title
    ins = [k for k, rx in _I.items() if rx.search(text)]
    best = ("GENERAL", 20)
    for k, w, rx in _E:
        if w > best[1] and rx.search(text):
            best = (k, w)
    return ins, best[0], best[1]


WRAPUP = re.compile(r"\b(?:sensex|nifty|dalal street)\b.*\b(?:points?|session|early trade|opening|closing|settles?|ends?|closes?|today|bleeds|rebounds?)\b|stock market today|closing bell", re.I)


UP = {"rises", "rise", "gains", "gain", "climbs", "climb", "jumps", "jump", "surges", "surge", "rallies", "rally", "higher", "up", "positive", "bullish", "advances", "rebounds", "rebound"}
DOWN = {"falls", "fall", "drops", "drop", "slips", "slip", "tumbles", "tumble", "slides", "slide", "declines", "decline", "lower", "down", "negative", "bearish", "sinks", "sink", "losses", "slumps", "slump"}


def signature(title: str) -> tuple[set[str], list[float], bool, int]:
    """(meaningful words, numbers in the headline, is it a daily market wrap-up, direction +1 / -1 / 0).
    Years and spans like "52-week" are not counted as numbers."""
    words = {w for w in re.findall(r"[a-z0-9]+", title.lower()) if len(w) > 2 and w not in STOP}
    plain = re.sub(r"\b\d+-(?:week|day|month|year)s?\b", " ", title, flags=re.I)
    nums = [float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*\.?\d*", plain) if len(n.replace(",", "").split(".")[0]) >= 2]
    up, down = bool(words & UP), bool(words & DOWN)
    return words, [n for n in nums if not 1900 <= n <= 2100], bool(WRAPUP.search(title)), (1 if up and not down else -1 if down and not up else 0)


def _close(x: float, y: float) -> bool:
    """Index levels within 1%; smaller numbers (points, paise) within 2, so "134 points" and "133 points" match."""
    return abs(x - y) <= (0.01 * max(x, y) if max(x, y) >= 1000 else max(2.0, 0.02 * max(x, y)))


def same_event(a, b) -> bool:
    """Two headlines (as signatures) report the same event when they share most of their meaningful words, they do not point in opposite
    directions (rises / falls), and their numbers agree: every number of the one with fewer numbers has a close match in the other.
    Daily market wrap-ups all look alike, so a wrap-up with numbers never joins one without."""
    (wa, na, ua, da), (wb, nb, ub, db_) = a, b
    common = len(wa & wb)
    if not (common >= 3 and common / max(1, min(len(wa), len(wb))) >= 0.7 or (common >= 2 and common / max(1, len(wa | wb)) >= 0.7)):
        return False
    if da * db_ < 0:
        return False
    if na and nb:
        few, many = (na, nb) if len(na) <= len(nb) else (nb, na)
        return all(any(_close(x, y) for y in many) for x in few)
    return not ((ua or ub) and bool(na) != bool(nb))


def freshness(age_sec: float) -> float:
    """100 for the first 10 minutes, then half every 3 hours."""
    return 100.0 if age_sec <= 600 else 100.0 * 0.5 ** ((age_sec - 600) / 10800)


def score(significance: int, reliability: int, age_sec: float, publishers: int) -> int:
    """0-100 priority: how much the event matters 45%, source reliability 20%, freshness 20%, confirmation by other publishers 15%.
    Even the most significant, fresh, official single-source story scores about 78 (High): Critical needs a second publisher."""
    corro = min(100, (max(1, publishers) - 1) * 50)
    return round(0.45 * significance + 0.20 * reliability + 0.20 * freshness(age_sec) + 0.15 * corro)


def band(s: int) -> str:
    return "Critical" if s >= 80 else "High" if s >= 60 else "Medium" if s >= 40 else "Low"
