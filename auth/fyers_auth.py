"""
Fyers API Authentication Module
Handles the authentication flow to get access token from Fyers API.
Loads and saves .env from the project root (parent of auth/).
"""

from fyers_apiv3 import fyersModel
import webbrowser
import os
from pathlib import Path
from dotenv import load_dotenv


def _get_project_root() -> Path:
    """Project root (parent of auth/). Same .env as data pipeline."""
    return Path(__file__).resolve().parent.parent


def _load_env_from_root() -> None:
    """Load .env from project root."""
    env_path = _get_project_root() / ".env"
    if env_path.exists():
        load_dotenv(env_path)


# Load environment variables from project root .env
_load_env_from_root()


class FyersAuth:
    """Handles Fyers API authentication"""
    
    def __init__(self):
        _load_env_from_root()
        self.client_id = os.getenv('CLIENT_ID') or os.getenv('FYERS_CLIENT_ID')
        self.secret_key = os.getenv('SECRET_KEY') or os.getenv('FYERS_SECRET_KEY')
        self.redirect_uri = os.getenv('REDIRECT_URI') or os.getenv('FYERS_REDIRECT_URI')
        self.state = os.getenv('STATE', 'sample_state')
        self.grant_type = "authorization_code"
        self.response_type = "code"
        
        # Validate required credentials
        if not all([self.client_id, self.secret_key, self.redirect_uri]):
            raise ValueError(
                "Missing required credentials. Set CLIENT_ID, SECRET_KEY, REDIRECT_URI (or FYERS_* variants) in .env at project root"
            )
        
        # Initialize session model
        self.session = fyersModel.SessionModel(
            client_id=self.client_id,
            redirect_uri=self.redirect_uri,
            response_type=self.response_type,
            state=self.state,
            secret_key=self.secret_key,
            grant_type=self.grant_type
        )
    
    def generate_auth_url(self):
        """Generate and return the authentication URL"""
        auth_url = self.session.generate_authcode()
        return auth_url
    
    def open_auth_url(self):
        """Open the authentication URL in the default browser"""
        auth_url = self.generate_auth_url()
        print(f"\nOpening authentication URL in browser...")
        print(f"URL: {auth_url}\n")
        webbrowser.open(auth_url, new=1)
        print("Please complete the login and copy the auth_code from the redirect URL")
        print("The auth_code will be in the URL parameter after 'auth_code='")
        return auth_url
    
    def get_access_token(self, auth_code):
        """
        Generate access token using the auth code
        
        Args:
            auth_code (str): Authorization code obtained from login redirect
            
        Returns:
            str: Access token
        """
        try:
            # Clean auth_code - remove any URL parameters or whitespace
            auth_code = auth_code.strip()
            if 'auth_code=' in auth_code:
                auth_code = auth_code.split('auth_code=')[1].split('&')[0]
            if '?' in auth_code and 'auth_code=' not in auth_code:
                auth_code = auth_code.split('?')[0]
            
            self.session.set_token(auth_code)
            response = self.session.generate_token()
            
            print(f"\nFull API Response: {response}")
            
            if 'access_token' in response:
                access_token = response['access_token']
                print(f"\n✓ Access token generated successfully!")
                return access_token
            elif 's' in response and response['s'] == 'error':
                print(f"\n❌ Fyers API Error:")
                print(f"  Error Code: {response.get('code', 'N/A')}")
                print(f"  Message: {response.get('message', 'N/A')}")
                if 'errno' in response:
                    print(f"  Error Number: {response['errno']}")
                print(f"\nCommon causes:")
                print("  - Invalid CLIENT_ID or SECRET_KEY")
                print("  - REDIRECT_URI doesn't match Fyers dashboard")
                print("  - Auth code expired (use immediately after generation)")
                print("  - Auth code already used")
                return None
            else:
                print(f"❌ Unexpected response format: {response}")
                return None
                
        except Exception as e:
            print(f"❌ Error generating access token: {e}")
            print(f"Response: {response if 'response' in locals() else 'N/A'}")
            import traceback
            traceback.print_exc()
            return None


def authenticate():
    """
    Interactive authentication flow
    
    Returns:
        str: Access token if successful, None otherwise
    """
    auth = FyersAuth()
    
    # Step 1: Open browser for authentication
    print("=" * 60)
    print("Fyers API Authentication")
    print("=" * 60)
    auth.open_auth_url()
    
    # Step 2: Get auth code from user
    auth_code = input("\nEnter the auth_code from the redirect URL: ").strip()
    
    if not auth_code:
        print("Error: Auth code cannot be empty")
        return None
    
    # Step 3: Generate access token
    access_token = auth.get_access_token(auth_code)
    
    if access_token:
        # Save to .env file
        save_token_to_env(access_token)
        return access_token
    
    return None


def save_token_to_env(access_token):
    """Save access token to .env file in project root."""
    env_file = _get_project_root() / ".env"

    # Read existing .env file
    if env_file.exists():
        lines = env_file.read_text(encoding="utf-8").splitlines(keepends=True)
        updated = False
        new_lines = []
        for line in lines:
            if line.strip().startswith("ACCESS_TOKEN="):
                new_lines.append(f"ACCESS_TOKEN={access_token}\n")
                updated = True
            else:
                new_lines.append(line)
        if not updated:
            new_lines.append(f"\nACCESS_TOKEN={access_token}\n")
        env_file.write_text("".join(new_lines), encoding="utf-8")
    else:
        env_file.write_text(f"ACCESS_TOKEN={access_token}\n", encoding="utf-8")

    print(f"\n✓ Access token saved to {env_file}")


if __name__ == "__main__":
    authenticate()

