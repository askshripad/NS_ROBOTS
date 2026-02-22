"""
Test Breeze (ICICI) session token using credentials from project root .env.
Run from project root: python auth/test_breeze_token.py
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

API_KEY = os.environ.get("BREEZE_API_KEY") or os.environ.get("BREEZE_APP_KEY")
API_SECRET = os.environ.get("BREEZE_SECRET_KEY") or os.environ.get("BREEZE_API_SECRET")
SESSION_TOKEN = os.environ.get("BREEZE_SESSION_TOKEN") or os.environ.get("BREEZE_SESSION_KEY")


def main():
    print("Breeze session test (using .env from project root)")
    print("  .env path:", env_path)
    print("  BREEZE_API_KEY:", (API_KEY[:8] + "..." if API_KEY and len(API_KEY) > 8 else API_KEY or "(not set)"))
    print("  BREEZE_SECRET_KEY:", "set" if API_SECRET else "(not set)")
    print("  BREEZE_SESSION_TOKEN:", "set" if SESSION_TOKEN else "(not set)")
    if not all([API_KEY, API_SECRET, SESSION_TOKEN]):
        print("\n  Result: FAIL - Set BREEZE_API_KEY, BREEZE_SECRET_KEY, BREEZE_SESSION_TOKEN in .env")
        return 1

    try:
        from breeze_connect import BreezeConnect
    except ImportError:
        print("\n  Result: FAIL - pip install breeze-connect")
        return 1

    try:
        api = BreezeConnect(api_key=API_KEY)
        api.generate_session(api_secret=API_SECRET, session_token=SESSION_TOKEN)
        # Light API call to confirm session is accepted (get_customer_details or get_names)
        resp = api.get_customer_details(api_session=api.session_key)
        if resp is None or (isinstance(resp, dict) and resp.get("Status") == 500):
            print("\n  Result: FAIL - Session created but API rejected (token expired?). Regenerate session at ICICI Breeze.")
            return 1
        print("\n  Result: OK - Session token is valid")
        return 0
    except Exception as e:
        err = str(e).lower()
        if "invalid" in err or "expired" in err or "session" in err:
            print("\n  Result: FAIL - Session token expired or invalid. Regenerate at ICICI Breeze (valid until midnight).")
        else:
            print("\n  Result: FAIL -", e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
