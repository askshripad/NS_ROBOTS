"""
Test Angel One session (login + feed token) using credentials from project root .env.
Run from project root: python auth/test_angel_token.py
"""

import os
import sys
from pathlib import Path

# Project root (parent of auth/)
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Load .env from root
env_path = ROOT / ".env"
if env_path.exists():
    try:
        from dotenv import load_dotenv
        load_dotenv(env_path)
    except ImportError:
        pass

API_KEY = os.environ.get("ANGEL_API_KEY")
CLIENT_CODE = os.environ.get("ANGEL_CLIENT_CODE")
PASSWORD = os.environ.get("ANGEL_MPIN") or os.environ.get("ANGEL_PASSWORD")
TOTP_SECRET = os.environ.get("ANGEL_TOTP_SECRET")


def main():
    print("Angel One session test (using .env from project root)")
    print("  .env path:", env_path)
    print("  ANGEL_API_KEY:", (API_KEY[:8] + "..." if API_KEY and len(API_KEY) > 8 else API_KEY or "(not set)"))
    print("  ANGEL_CLIENT_CODE:", CLIENT_CODE or "(not set)")
    print("  ANGEL_MPIN/ANGEL_PASSWORD:", "set" if PASSWORD else "(not set)")
    print("  ANGEL_TOTP_SECRET:", "set" if TOTP_SECRET else "(not set)")
    if not all([API_KEY, CLIENT_CODE, PASSWORD, TOTP_SECRET]):
        print("\n  Result: FAIL - Set ANGEL_API_KEY, ANGEL_CLIENT_CODE, ANGEL_MPIN, ANGEL_TOTP_SECRET in .env")
        return 1

    try:
        from SmartApi import SmartConnect
        import pyotp
    except ImportError as e:
        print("\n  Result: FAIL - pip install smartapi-python pyotp:", e)
        return 1

    try:
        api = SmartConnect(api_key=API_KEY)
        totp = pyotp.TOTP(TOTP_SECRET).now()
        session = api.generateSession(clientCode=CLIENT_CODE, password=PASSWORD, totp=totp)
        if not session.get("status"):
            print("\n  Result: FAIL - Login failed:", session.get("message", "Unknown"))
            return 1
        api.getfeedToken()
        print("\n  Result: OK - Session and feed token are valid")
        return 0
    except Exception as e:
        err = str(e).lower()
        if "rate" in err or "access" in err or "denied" in err:
            print("\n  Result: FAIL - Rate limit or access denied. Wait a minute and try again.")
        else:
            print("\n  Result: FAIL -", e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
