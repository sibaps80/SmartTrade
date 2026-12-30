import json
import os
from dataclasses import dataclass, asdict, field
import copy
from .orderflow.signals import OFConfig
from .optrade import DEFAULT_OPTIONS

DATA_DIR = os.environ.get("DATA_DIR", "/data")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")


@dataclass
class Settings:
    paper: bool = os.environ.get("PAPER_TRADE", "true").lower() != "false"  # SAFE DEFAULT
    broker: str = "dhan"              # order broker when paper=False: dhan | zerodha
    underlying: str = "NIFTY"
    timeframe_sec: int = 300
    tick: float = 0.05
    row_size: float = 10.0            # footprint row height in points (chart and signals)
    lots: int = 1
    lot_size: int = 75
    multiplier: float = 1.0           # rupees per point per quantity unit (CRUDEOIL lot = 100)
    sl_atr: float = 1.5
    tp_atr: float = 3.0
    fallback_stop_pts: float = 20.0   # used until ATR has warmed up
    max_daily_loss: float = 5000.0
    max_trades_per_day: int = 10
    cooldown_bars: int = 2
    entry_from: str = "09:30"
    entry_until: str = "15:00"
    squareoff_at: str = "15:15"
    inst: dict = field(default_factory=lambda: {"dhan_security_id": "", "dhan_segment": "NSE_FNO", "kite_symbol": "", "kite_exchange": "NFO"})
    of: dict = field(default_factory=lambda: asdict(OFConfig()))
    options: dict = field(default_factory=lambda: copy.deepcopy(DEFAULT_OPTIONS))   # option trades on signals, per market: off | paper | live


def load() -> Settings:
    s = Settings()
    try:
        with open(SETTINGS_FILE) as f:
            for k, v in json.load(f).items():
                if hasattr(s, k):
                    setattr(s, k, v)
    except FileNotFoundError:
        pass
    return s


def save(s: Settings):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(SETTINGS_FILE, "w") as f:
        json.dump(asdict(s), f, indent=2)
