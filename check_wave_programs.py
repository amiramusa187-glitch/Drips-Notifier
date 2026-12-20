"""
One-off diagnostic. Run this once to see every Wave program Drips knows
about and figure out which ID is actually current. Uses your existing
auth_state.json — no new login needed.
"""

import base64
import json
import os
from pathlib import Path
from playwright.sync_api import sync_playwright

DATA_DIR = Path(os.environ.get("DATA_DIR", Path(__file__).parent))
DATA_DIR.mkdir(parents=True, exist_ok=True)
STATE_FILE = DATA_DIR / "auth_state.json"


def seed_state_file() -> None:
    auth_state_b64 = os.environ.get("AUTH_STATE_B64")
    force_reseed = os.environ.get("FORCE_RESEED") == "1"
    replacing_saved_state = force_reseed and STATE_FILE.exists()
    if not auth_state_b64 or (STATE_FILE.exists() and not force_reseed):
        if force_reseed and not auth_state_b64:
            print("[error] FORCE_RESEED=1 but AUTH_STATE_B64 is not set; keeping saved session")
        return

    try:
        state = json.loads(base64.b64decode(auth_state_b64, validate=True).decode("utf-8"))
        if not isinstance(state, dict) or "cookies" not in state:
            raise ValueError('decoded JSON does not contain a "cookies" key')
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as e:
        print(f"[error] AUTH_STATE_B64 could not seed {STATE_FILE}: {e}")
        return

    STATE_FILE.write_text(json.dumps(state))
    if replacing_saved_state:
        print(f"[session] FORCE_RESEED=1; replaced saved session at {STATE_FILE}")
    print(f"[session] seeded saved session at {STATE_FILE}")


seed_state_file()

with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    context = browser.new_context(storage_state=str(STATE_FILE))

    resp = context.request.get("https://wave-api.drips.network/api/wave-programs?limit=100")
    print(f"Status: {resp.status}\n")

    data = resp.json()
    print("Raw response:")
    print(json.dumps(data, indent=2))

    program = data["data"][0]
    program_id = program["id"]

    print("\n" + "=" * 50)
    print("Checking issues with NO state filter...")
    issues_resp = context.request.get(
        f"https://wave-api.drips.network/api/issues?limit=25&waveProgramId={program_id}&sortBy=updatedAt"
    )
    issues_data = issues_resp.json()
    issues = issues_data.get("data", issues_data if isinstance(issues_data, list) else [])
    print(f"Found {len(issues)} issue(s) with no state filter\n")
    for issue in issues[:5]:
        print(json.dumps(issue, indent=2))
        print("-" * 40)

    browser.close()
