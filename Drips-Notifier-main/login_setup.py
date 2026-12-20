"""
Run this ONCE (and again only if your session fully expires — likely
weeks apart, not minutes). Opens a real visible browser, you log into
Drips normally with GitHub, then it saves the session to auth_state.json
or auth_state_<account>.json when an account name is supplied.
so bot.py can reuse it without you touching DevTools again.
"""

import sys
from pathlib import Path
from playwright.sync_api import sync_playwright

account_name = sys.argv[1].strip() if len(sys.argv) > 1 else ""
STATE_FILE = Path(__file__).parent / (
    f"auth_state_{account_name}.json" if account_name else "auth_state.json"
)
LOGIN_URL = "https://www.drips.network/wave"


def main():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context()
        page = context.new_page()
        page.goto(LOGIN_URL)

        print("\n" + "=" * 60)
        print("A browser window just opened.")
        print("Log into Drips Wave with GitHub as you normally would.")
        print("Once you're logged in and can see the Wave dashboard,")
        print("come back here and press Enter.")
        print("=" * 60 + "\n")
        input("Press Enter once logged in... ")

        context.storage_state(path=str(STATE_FILE))
        print(f"Session saved to {STATE_FILE}")
        print("You can close the browser window now. Run bot.py next.")

        browser.close()


if __name__ == "__main__":
    main()
