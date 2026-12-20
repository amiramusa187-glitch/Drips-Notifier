"""
Drips Wave notifier + one-click apply, via a real Discord bot.
Runs any number of Drips accounts (ACCOUNT_1_*, ACCOUNT_2_*, ...) in one bot.

Flow:
  - Every POLL_SECONDS, fetch open Wave issues once (shared list) and post
    each new, non-completed, unassigned issue to Discord
  - Each message has one Apply button PER ACCOUNT
  - Nothing is submitted until someone clicks their account's button
  - On click, that account applies with its own session + application text
  - If AUTO_WITHDRAW_MINUTES pass with no assignment, that account's
    application is withdrawn automatically and Discord is notified

Apply is always an explicit click. Auto-withdraw only undoes your own
pending application after a timeout; it never applies anywhere.
"""

import asyncio
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path

import discord
from dotenv import load_dotenv
from playwright.async_api import async_playwright, BrowserContext

load_dotenv()

# ---- Config --------------------------------------------------------------

WAVE_PROGRAM_ID = os.environ["WAVE_PROGRAM_ID"]
API = "https://wave-api.drips.network/api"

ISSUES_PAGE_URL = "https://www.drips.network/wave/contributors/issues"
ISSUES_API_URL = (
    f"{API}/issues?limit=25&waveProgramId={WAVE_PROGRAM_ID}"
    "&state=open&sortBy=updatedAt"
)

BROWSER_HEADERS = {
    "Accept": "*/*",
    "Origin": "https://www.drips.network",
    "Referer": "https://www.drips.network/",
}


def application_url(issue_id: str) -> str:
    return f"{API}/wave-programs/{WAVE_PROGRAM_ID}/issues/{issue_id}/applications"


def issue_detail_url(issue_id: str) -> str:
    return f"{API}/wave-programs/{WAVE_PROGRAM_ID}/issues/{issue_id}"


def withdraw_url(issue_id: str, application_id: str) -> str:
    return f"{API}/wave-programs/{WAVE_PROGRAM_ID}/issues/{issue_id}/applications/{application_id}/withdraw"


DISCORD_BOT_TOKEN = os.environ["DISCORD_BOT_TOKEN"]
DISCORD_CHANNEL_ID = int(os.environ["DISCORD_CHANNEL_ID"])

POLL_SECONDS = int(os.environ.get("POLL_SECONDS", 120))
MIN_POLL_SECONDS = 120
PAGE_REFRESH_SECONDS = 480  # reload the real page every 8 min to keep tokens fresh
AUTO_WITHDRAW_MINUTES = int(os.environ.get("AUTO_WITHDRAW_MINUTES", 45))

SEEN_FILE = Path(__file__).parent / "seen_issues.json"
PENDING_FILE = Path(__file__).parent / "pending_applications.json"


@dataclass
class Account:
    name: str
    state_file: Path
    application_text: str
    context: BrowserContext = None
    alive: bool = True
    last_refresh: float = 0.0


def load_accounts() -> list:
    accounts = []
    for n in range(1, 10):
        name = os.environ.get(f"ACCOUNT_{n}_NAME", "").strip()
        if not name:
            continue
        accounts.append(Account(
            name=name,
            state_file=Path(__file__).parent / f"auth_state_{name.lower()}.json",
            application_text=os.environ.get(
                f"ACCOUNT_{n}_APPLICATION_TEXT",
                "Hello, can I work on this to implement this fix?",
            ),
        ))
    return accounts


ACCOUNTS = load_accounts()


def get_account(name: str):
    return next((a for a in ACCOUNTS if a.name == name), None)


# ---- Persistence + filters -------------------------------------------------

def load_seen() -> set:
    return set(json.loads(SEEN_FILE.read_text())) if SEEN_FILE.exists() else set()


def save_seen(seen: set) -> None:
    SEEN_FILE.write_text(json.dumps(sorted(seen)))


def load_pending() -> dict:
    """"<account>|<issue_id>" -> {account, issue_id, application_id, applied_at, title}"""
    return json.loads(PENDING_FILE.read_text()) if PENDING_FILE.exists() else {}


def save_pending(pending: dict) -> None:
    PENDING_FILE.write_text(json.dumps(pending))


def is_completed(issue: dict) -> bool:
    if issue.get("state") != "open":
        return True
    return bool(issue.get("gitHubClosedAt") or issue.get("completedAt") or issue.get("resolvedInWave"))


def should_notify(issue: dict) -> bool:
    """Every issue qualifies, except completed or already-assigned ones."""
    return not is_completed(issue) and issue.get("assignedApplicant") is None


class AllSessionsDead(Exception):
    pass


# ---- Discord ---------------------------------------------------------------

client = discord.Client(intents=discord.Intents.default())


class ApplyView(discord.ui.View):
    """One Apply button per live account, per issue message."""

    def __init__(self, issue_id: str, title: str):
        super().__init__(timeout=None)
        self.issue_id = issue_id
        self.title = title
        for account in ACCOUNTS:
            if account.alive:
                self.add_item(self._make_button(account))

    def _make_button(self, account: Account) -> discord.ui.Button:
        button = discord.ui.Button(
            label=f"Apply as {account.name}", style=discord.ButtonStyle.green, emoji="✅"
        )

        async def callback(interaction: discord.Interaction):
            button.disabled = True
            button.label = f"{account.name}: applying..."
            await interaction.response.edit_message(view=self)
            try:
                resp = await account.context.request.post(
                    application_url(self.issue_id),
                    data=json.dumps({"applicationText": account.application_text}),
                    headers={**BROWSER_HEADERS, "Content-Type": "application/json"},
                )
                if resp.status in (200, 201):
                    button.label = f"{account.name}: applied ✅"
                    button.style = discord.ButtonStyle.gray
                    body = await resp.json()
                    app_id = body.get("id") or body.get("applicationId")
                    if app_id:
                        pending = load_pending()
                        pending[f"{account.name}|{self.issue_id}"] = {
                            "account": account.name,
                            "issue_id": self.issue_id,
                            "application_id": app_id,
                            "applied_at": time.time(),
                            "title": self.title,
                        }
                        save_pending(pending)
                    else:
                        print(f"[apply-warn:{account.name}] no application id in response: {body}")
                else:
                    button.label = f"{account.name}: failed ({resp.status})"
                    button.style = discord.ButtonStyle.red
                    print(f"[apply-error:{account.name}] {resp.status}: {await resp.text()}")
            except Exception as e:
                button.label = f"{account.name}: failed"
                button.style = discord.ButtonStyle.red
                print(f"[apply-error:{account.name}] exception: {e}")
            await interaction.edit_original_response(view=self)

        button.callback = callback
        return button


# ---- Sessions --------------------------------------------------------------

async def refresh_session(account: Account) -> bool:
    """Load the real page so the app's own JS silently refreshes the token."""
    page = await account.context.new_page()
    try:
        await page.goto(ISSUES_PAGE_URL, wait_until="domcontentloaded", timeout=30000)
        try:
            await page.wait_for_load_state("networkidle", timeout=5000)
        except Exception:
            pass
        if "login" in page.url or "signin" in page.url:
            return False
    finally:
        await page.close()
    account.last_refresh = time.time()
    return True


async def mark_dead(account: Account, channel) -> None:
    if not account.alive:
        return
    account.alive = False
    await channel.send(
        f"⚠️ Drips session expired for **{account.name}**. Run "
        f"`python login_setup.py {account.name.lower()}` and restart the bot."
    )


# ---- Auto-withdraw ---------------------------------------------------------

LIST_FOR_LOOKUP_URL = (
    f"{API}/issues?limit=100&waveProgramId={WAVE_PROGRAM_ID}"
    "&state=open&sortBy=updatedAt"
)
_lookup_warned = set()


async def fetch_issue(account: Account, issue_id: str):
    """Return the current issue dict, or None if it can't be found.

    Tries the single-issue URL first; if that doesn't give clean JSON,
    falls back to scanning the (known-working) issues list.
    """
    try:
        r = await account.context.request.get(issue_detail_url(issue_id))
        if r.status == 200:
            body = await r.json()
            issue = body.get("data", body) if isinstance(body, dict) else None
            if isinstance(issue, dict) and "id" in issue:
                return issue
    except Exception:
        pass

    try:
        r = await account.context.request.get(LIST_FOR_LOOKUP_URL)
        body = await r.json()
        for issue in body.get("data", []):
            if issue.get("id") == issue_id:
                return issue
    except Exception as e:
        print(f"[withdraw-check:{account.name}] list lookup failed: {e}")
    return None


async def withdraw_check_loop(channel):
    while not client.is_closed():
        await asyncio.sleep(60)
        pending = load_pending()
        changed = False

        for key, info in list(pending.items()):
            age_min = (time.time() - info["applied_at"]) / 60
            if age_min < AUTO_WITHDRAW_MINUTES:
                continue
            account = get_account(info["account"])
            if account is None or not account.alive:
                continue

            issue = await fetch_issue(account, info["issue_id"])
            if issue is None:
                # Not in the open list: probably closed or completed. Don't
                # guess; log once, and stop tracking after 6 hours.
                if key not in _lookup_warned:
                    print(f"[withdraw-check:{account.name}] can't find '{info['title']}' in open issues, will keep checking")
                    _lookup_warned.add(key)
                if age_min > 360:
                    del pending[key]
                    changed = True
                continue

            if issue.get("assignedApplicant") is not None:
                print(f"[withdraw-check:{account.name}] '{info['title']}' already assigned, untracking")
                del pending[key]
                changed = True
                continue

            try:
                w = await account.context.request.post(
                    withdraw_url(info["issue_id"], info["application_id"]),
                    headers=BROWSER_HEADERS,
                )
                if w.status in (200, 201, 204):
                    await channel.send(
                        f"↩️ **{account.name}**: auto-withdrew application for "
                        f"**{info['title']}** — no assignment after {AUTO_WITHDRAW_MINUTES} min."
                    )
                    print(f"[withdraw:{account.name}] withdrew '{info['title']}'")
                else:
                    print(f"[withdraw-error:{account.name}] {w.status}: {await w.text()}")
            except Exception as e:
                print(f"[withdraw-error:{account.name}] exception: {e}")

            del pending[key]
            changed = True

        if changed:
            save_pending(pending)


# ---- Polling ---------------------------------------------------------------

async def poll_once(channel, seen: set) -> set:
    for account in ACCOUNTS:
        if account.alive and time.time() - account.last_refresh > PAGE_REFRESH_SECONDS:
            print(f"[poll] refreshing session for {account.name}...")
            if not await refresh_session(account):
                await mark_dead(account, channel)

    live = [a for a in ACCOUNTS if a.alive]
    if not live:
        raise AllSessionsDead()

    reader = live[0]  # shared issue list, so one account is enough to read it
    resp = await reader.context.request.get(ISSUES_API_URL)
    if resp.status == 401:
        if not await refresh_session(reader):
            await mark_dead(reader, channel)
            return seen
        resp = await reader.context.request.get(ISSUES_API_URL)
        if resp.status == 401:
            await mark_dead(reader, channel)
            return seen

    data = await resp.json()
    issues = data.get("data", data if isinstance(data, list) else [])
    print(f"[poll] {len(issues)} issues fetched (via {reader.name})")

    for issue in issues:
        issue_id = issue["id"]
        if issue_id in seen:
            continue
        seen.add(issue_id)
        if not should_notify(issue):
            continue

        title = issue.get("title", "Untitled issue")
        print(f"[new] {title}")
        repo = issue.get("repo", {})
        repo_url = repo.get("gitHubRepoUrl", "")
        number = issue.get("gitHubIssueNumber", "")
        link = f"{repo_url}/issues/{number}" if repo_url and number else ""
        embed = discord.Embed(
            title=title,
            url=link or None,
            description=(
                f"Repo: **{repo.get('gitHubRepoFullName', 'unknown repo')}** · "
                f"Points: **{issue.get('points', '?')}**"
            ),
            color=0x58C165,
        )
        await channel.send(embed=embed, view=ApplyView(issue_id, title))

    save_seen(seen)
    for account in ACCOUNTS:
        if account.alive:
            await account.context.storage_state(path=str(account.state_file))
    return seen


async def poll_loop(channel):
    seen = load_seen()
    interval = max(POLL_SECONDS, MIN_POLL_SECONDS)
    while not client.is_closed():
        try:
            seen = await poll_once(channel, seen)
        except AllSessionsDead:
            print("[error] every account session is dead, stopping")
            break
        except Exception as e:
            print(f"[warn] cycle failed: {e}")
        await asyncio.sleep(interval)


@client.event
async def on_ready():
    print(f"Logged in as {client.user}")
    channel = client.get_channel(DISCORD_CHANNEL_ID)
    if channel is None:
        print(f"[error] Could not find channel {DISCORD_CHANNEL_ID}. Check DISCORD_CHANNEL_ID and bot access.")
        return
    print(f"[poll] watching #{channel.name} with accounts: {', '.join(a.name for a in ACCOUNTS)}")
    client.loop.create_task(withdraw_check_loop(channel))
    client.loop.create_task(poll_loop(channel))


async def main():
    if not ACCOUNTS:
        print("No accounts configured. Set ACCOUNT_1_NAME (and ACCOUNT_2_NAME) in .env.")
        return

    missing = [a for a in ACCOUNTS if not a.state_file.exists()]
    if missing:
        for a in ACCOUNTS:
            print(f"  {a.name}: {a.state_file.name} [{'OK' if a.state_file.exists() else 'MISSING'}]")
        print("\nFor each MISSING account run:  python login_setup.py <name in lowercase>")
        return

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        for account in ACCOUNTS:
            account.context = await browser.new_context(storage_state=str(account.state_file))
        async with client:
            await client.start(DISCORD_BOT_TOKEN)


if __name__ == "__main__":
    asyncio.run(main())
