"""
Pipeline config: project root, .env, paths, broker order, symbol list.
All paths and env are resolved from project root. No business logic.
"""

from pathlib import Path
import os

# Load .env from project root (done once when module is first imported)
_ROOT: Path | None = None


def get_project_root() -> Path:
    """Project root (parent of data/). Used for .env, stock_list.txt, data/ohlcv15.db."""
    global _ROOT
    if _ROOT is not None:
        return _ROOT
    # Env override for tests or alternate layouts
    if os.environ.get("NS_ROBOTS_ROOT"):
        _ROOT = Path(os.environ["NS_ROBOTS_ROOT"]).resolve()
        return _ROOT
    # This file is at .../NS_Robots/data/pipeline/config.py -> root = parent of data/
    this_file = Path(__file__).resolve()
    # parent = pipeline, parent.parent = data, parent.parent.parent = project root
    _ROOT = this_file.parent.parent.parent
    return _ROOT


def _ensure_dotenv_loaded() -> None:
    """Load .env from project root once."""
    root = get_project_root()
    env_path = root / ".env"
    if env_path.exists():
        try:
            from dotenv import load_dotenv
            load_dotenv(env_path)
        except ImportError:
            pass  # run without python-dotenv: rely on existing os.environ


def get_db_path() -> Path:
    """Path to SQLite DB: data/ohlcv15.db under project root."""
    return get_project_root() / "data" / "ohlcv15.db"


def get_logs_dir() -> Path:
    """Directory for pipeline run logs: data/logs/ under project root."""
    return get_project_root() / "data" / "logs"


def get_stock_list_path() -> Path:
    """Path to symbol list: stock_list.txt at project root."""
    return get_project_root() / "stock_list.txt"


def get_broker_order() -> tuple[str, str, str]:
    """
    (BROKER1, BROKER2, BROKER3) from .env, normalized to lowercase.
    Empty or commented slot is returned as "" so pipeline skips it.
    Allowed: BROKER1/BROKER2 in ('angel','breeze'), BROKER3 = 'fyers'.
    """
    _ensure_dotenv_loaded()
    b1 = (os.environ.get("BROKER1") or "angel").strip().lower()
    b2 = (os.environ.get("BROKER2") or "").strip().lower()
    b3 = (os.environ.get("BROKER3") or "fyers").strip().lower()
    if b1 not in ("angel", "breeze"):
        b1 = "angel"
    if b2 not in ("angel", "breeze"):
        b2 = ""
    if b3 != "fyers":
        b3 = "fyers"
    return (b1, b2, b3)


def get_pipeline_brokers() -> list[str]:
    """
    Brokers to try in order. If PIPELINE_BROKERS is set (comma-separated), use that;
    else use BROKER1, BROKER2, BROKER3 (empty/commented slots skipped).
    E.g. comment BROKER2 to try only BROKER1 then BROKER3.
    """
    _ensure_dotenv_loaded()
    raw = os.environ.get("PIPELINE_BROKERS", "").strip()
    if raw:
        return [s.strip().lower() for s in raw.split(",") if s.strip()]
    return [b for b in get_broker_order() if b]


def get_holidays_path() -> Path:
    """Path to market holidays list: data/holidays.txt (one YYYY-MM-DD per line; # = comment)."""
    return get_project_root() / "data" / "holidays.txt"


def load_holidays() -> set[str]:
    """
    Load market holiday dates from data/holidays.txt. Skips weekends in gap logic;
    use this for exchange holidays (e.g. 2026-01-26 Republic Day).
    Returns set of 'YYYY-MM-DD'. Lines starting with # or empty are ignored.
    """
    path = get_holidays_path()
    if not path.exists():
        return set()
    out = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip().split("#")[0].strip()
        if not s:
            continue
        if len(s) >= 10 and s[4] == "-" and s[7] == "-":
            out.add(s[:10])
    return out


def load_symbols() -> list[str]:
    """Load symbol list from stock_list.txt at project root. Strips lines, skips empty."""
    path = get_stock_list_path()
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8")
    symbols = [s.strip() for s in text.splitlines() if s.strip()]
    return symbols


if __name__ == "__main__":
    # Step 1 validation: run from project root: python -m data.pipeline.config
    root = get_project_root()
    print("Step 1 - Config validation")
    print("  get_project_root():", root)
    print("  get_db_path():     ", get_db_path())
    print("  get_logs_dir():    ", get_logs_dir())
    print("  get_stock_list_path():", get_stock_list_path())
    print("  get_broker_order():", get_broker_order())
    syms = load_symbols()
    print("  load_symbols():   ", len(syms), "symbols, first 5:", syms[:5] if syms else "[]")
    print("  stock_list exists:", get_stock_list_path().exists())
    print("  .env exists:       ", (root / ".env").exists())
