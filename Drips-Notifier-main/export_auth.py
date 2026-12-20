import base64
import sys
from pathlib import Path

account_name = sys.argv[1].strip() if len(sys.argv) > 1 else ""
state_file = Path(__file__).parent / (
    f"auth_state_{account_name}.json" if account_name else "auth_state.json"
)
data = base64.b64encode(state_file.read_bytes()).decode()

try:
    import tkinter

    root = tkinter.Tk()
    root.withdraw()
    root.clipboard_clear()
    root.clipboard_append(data)
    root.update()
    root.destroy()
except Exception:
    raise SystemExit("Could not copy the session to the clipboard.")
