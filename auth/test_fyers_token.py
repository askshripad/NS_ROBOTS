"""
Test Fyers access token from project root .env.
Run from project root: python auth/test_fyers_token.py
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

CLIENT_ID = os.environ.get("CLIENT_ID") or os.environ.get("FYERS_CLIENT_ID")
ACCESS_TOKEN = os.environ.get("ACCESS_TOKEN") or os.environ.get("FYERS_ACCESS_TOKEN")


def main():
    print("Fyers token test (using .env from project root)")
    print("  .env path:", env_path)
    print("  CLIENT_ID:", (CLIENT_ID[:20] + "..." if CLIENT_ID and len(CLIENT_ID) > 20 else CLIENT_ID or "(not set)"))
    print("  ACCESS_TOKEN:", "set" if ACCESS_TOKEN else "(not set)")
    if not CLIENT_ID or not ACCESS_TOKEN:
        print("\n  Result: FAIL - Set CLIENT_ID and ACCESS_TOKEN in .env")
        return 1

    try:
        from fyers_apiv3 import fyersModel
    except ImportError:
        print("\n  Result: FAIL - pip install fyers-apiv3")
        return 1

    log_path = ROOT / "data" / "logs"
    log_path.mkdir(parents=True, exist_ok=True)
    fyers = fyersModel.FyersModel(
        client_id=CLIENT_ID,
        token=ACCESS_TOKEN,
        log_path=str(log_path),
    )

    # Minimal API call to validate token (profile is light)
    response = fyers.get_profile()
    code = response.get("code")
    if code == 200:
        print("\n  Result: OK - Token is valid")
        return 0
    if code == 401:
        print("\n  Result: FAIL - 401 Unauthorized (token expired or invalid). Run: python auth/fyers_auth.py")
        return 1
    print("\n  Result: FAIL -", response.get("message") or response)
    return 1


if __name__ == "__main__":
    sys.exit(main())
