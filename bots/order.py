"""
Bracket order placement for live algos (shared by ns_ilt and other bots).
Supports Angel One and Fyers; dry_run only logs, no broker call.
"""

from __future__ import annotations

from typing import Any

# Broker clients set by live_algo (or other bot) before calling place_bracket_order
_angel_client: Any = None
_fyers_client: Any = None
_broker: str = "fyers"


def set_broker_clients(broker: str, angel_client: Any = None, fyers_client: Any = None) -> None:
    """Set broker and API clients for order placement."""
    global _broker, _angel_client, _fyers_client
    _broker = (broker or "fyers").strip().lower()
    _angel_client = angel_client
    _fyers_client = fyers_client


def place_bracket_order(
    symbol: str,
    direction: str,
    qty: int,
    entry: float,
    sl: float,
    target: float,
    dry_run: bool = False,
) -> dict:
    """
    Place a bracket order (entry + SL + target). One position per call.
    direction: "BUY" | "SELL"
    Returns: {"ok": bool, "order_id": str|None, "message": str}
    """
    if dry_run:
        msg = f"DRY RUN: would place bracket order {direction} {symbol} qty={qty} entry={entry:.2f} sl={sl:.2f} target={target:.2f}"
        return {"ok": True, "order_id": None, "message": msg}

    if _broker == "angel" and _angel_client is not None:
        return _place_bracket_angel(symbol, direction, qty, entry, sl, target)
    if _broker == "fyers" and _fyers_client is not None:
        return _place_bracket_fyers(symbol, direction, qty, entry, sl, target)

    return {"ok": False, "order_id": None, "message": f"No broker client for {_broker}"}


def _place_bracket_angel(
    symbol: str,
    direction: str,
    qty: int,
    entry: float,
    sl: float,
    target: float,
) -> dict:
    """Place bracket order via Angel One SmartAPI. TODO: wire to actual Angel BO API."""
    # Angel BO: order_type BRACKET, transaction_type BUY/SELL, product MIS, price/sl/target
    # See SmartAPI placeOrder and bracket order params for your broker version.
    try:
        # Placeholder: implement Angel bracket order (e.g. placeOrder with order_type="BRACKET")
        return {"ok": False, "order_id": None, "message": "Angel bracket order not implemented; implement in bots.order._place_bracket_angel"}
    except Exception as e:
        return {"ok": False, "order_id": None, "message": str(e)}


def _place_bracket_fyers(
    symbol: str,
    direction: str,
    qty: int,
    entry: float,
    sl: float,
    target: float,
) -> dict:
    """Place bracket order via Fyers. TODO: wire to actual Fyers bracket/BO API."""
    # Fyers: place order with product "BO" (bracket), stop loss and target in request
    try:
        # Placeholder: implement Fyers bracket order
        return {"ok": False, "order_id": None, "message": "Fyers bracket order not implemented; implement in bots.order._place_bracket_fyers"}
    except Exception as e:
        return {"ok": False, "order_id": None, "message": str(e)}
