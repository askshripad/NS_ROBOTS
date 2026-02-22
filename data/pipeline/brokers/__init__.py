# Broker adapters: same fetch contract (symbol, interval, from_datetime, to_datetime) -> list of bars.
# Angel, Breeze, Fyers. Pipeline uses get_adapter(name) and adapter.fetch(...).

from .base import normalize_bars, Bar
from .angel import fetch_angel
from .fyers import fetch_fyers
from .breeze import fetch_breeze

__all__ = ["normalize_bars", "Bar", "fetch_angel", "fetch_fyers", "fetch_breeze", "get_adapter"]


def get_adapter(name: str):
    """Return fetch function for broker 'angel', 'breeze', or 'fyers'."""
    name = (name or "").strip().lower()
    if name == "angel":
        return fetch_angel
    if name == "breeze":
        return fetch_breeze
    if name == "fyers":
        return fetch_fyers
    raise ValueError(f"Unknown broker adapter: {name!r}. Use angel, breeze, or fyers.")
