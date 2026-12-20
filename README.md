# Drips Wave Notifier + Apply Button

Posts new matching Wave issues to Discord with an **Apply** button.
By default, nothing gets submitted until you click it, per issue.

## 1. Create the Discord bot

This version needs a real bot (not just a webhook), because Discord
buttons require a bot connection to send data back.

1. Go to https://discord.com/developers/applications → **New Application**
   → name it anything (e.g. "Drips Notifier")
2. Left sidebar → **Bot** → **Reset Token** → copy it. This goes in
   `DISCORD_BOT_TOKEN`. Treat it like a password — anyone with it can
   control the bot.
3. Still on the Bot page, make sure **Public Bot** can stay off (only
   you need to invite it)
4. Left sidebar → **OAuth2** → **URL Generator**:
   - Scopes: check `bot`
   - Bot Permissions: check `Send Messages`, `Embed Links`
   - Copy the generated URL at the bottom, open it in your browser,
     pick your server, authorize
5. In Discord, enable **Developer Mode**: User Settings → Advanced →
   Developer Mode → on
6. Right-click the channel you want alerts in → **Copy Channel ID** →
   this goes in `DISCORD_CHANNEL_ID`

## 2. Install

```bash
pip install -r requirements.txt --break-system-packages
playwright install chromium
cp .env.example .env
```

Fill in `.env`: `DISCORD_BOT_TOKEN`, `DISCORD_CHANNEL_ID`, and
`APPLICATION_TEXT` (the message sent when you click Apply — edit it to
sound like you, not a template).

## 3. Log in once

```bash
python login_setup.py
```

Browser opens, log into Drips with GitHub, press Enter in the terminal
once logged in. Saves `auth_state.json`.

## Adding an account

Set `ACCOUNTS=alice,bob`. Each account uses a separate session file and may
override the shared application text and auto-apply setting with
`APPLICATION_TEXT_ALICE` and `AUTO_APPLY_ALICE` (and the equivalent `BOB`
variables). Log in separately with `python login_setup.py alice`; it writes
`auth_state_alice.json`. Run `python export_auth.py alice` to copy that
session's one-line base64 value to your clipboard for `AUTH_STATE_B64_ALICE`.
On Railway, these session files are stored under `DATA_DIR`.

## 4. Run the bot

```bash
python bot.py
```

It joins your server and starts polling. When a match shows up, you'll
see an embed with an **✅ Apply** button. Click it, and it submits
`APPLICATION_TEXT` to that specific issue using your logged-in session.
The button then shows "Applied ✅" or "Failed" so you know the result.

## Things worth knowing

- **You decide per issue** — clicking is still a real action each time,
  nothing applies automatically in the background.
- **Optional auto-apply** — set `AUTO_APPLY=true` to apply new qualifying
  issues automatically. `MAX_AUTO_APPLY_PER_POLL` and
  `MAX_AUTO_APPLY_PER_REPO` both default to `3`, limiting applications per
  poll and per repository respectively. `AUTO_APPLY_SKIP_BACKLOG=true` (the
  default) makes the first poll after an
  empty/new `seen_issues.json` establish a baseline instead of applying to
  existing issues. Auto-applied issues use the same auto-withdraw behavior.
- **Multiple accounts** â€” `AUTO_APPLY_ACCOUNTS_PER_ISSUE` defaults to `1`;
  it limits how many configured accounts automatically apply to one issue.
- **Blocklist** â€” `BLOCKED_REPOS`, `BLOCKED_OWNERS`, and
  `BLOCKED_MAINTAINERS` prevent both notifications and applications. They are
  comma-separated, case-insensitive, and additive to the safe defaults:
  `Consulting-Manao/tansu` is blocked by repo and `tupai` by maintainer.
  Repository entries support globs such as `Consulting-Manao/*`. Set
  `BLOCK_DEBUG=1` to log the top-level issue and repository field names from
  the first issue the bot sees, which helps identify maintainer fields without
  printing their values.
- **This uses an internal, undocumented Drips endpoint**, not their
  public UI flow. I don't know their ToS stance on this specifically —
  worth checking their docs/Discord before relying on it heavily.
- **If the session dies**, the bot posts a warning in your channel
  telling you to rerun `login_setup.py`.
- Application text is currently the same for every issue. If you want
  it to vary per issue (referencing the specific repo/problem), that's
  a further change — say the word and I'll add a way to customize it
  before sending, e.g. a modal that pops up on click instead of an
  instant submit.
