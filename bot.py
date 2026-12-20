"""Drips Wave notifier with manual and optional automatic multi-account apply."""

import asyncio
import base64
import json
import os
import tempfile
import time
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from urllib.parse import urlparse

import discord
from dotenv import load_dotenv
from playwright.async_api import BrowserContext, async_playwright

load_dotenv()
WAVE_PROGRAM_ID = os.environ["WAVE_PROGRAM_ID"]
API = "https://wave-api.drips.network/api"
ISSUES_PAGE_URL = "https://www.drips.network/wave/contributors/issues"
ISSUES_API_URL = f"{API}/issues?limit=25&waveProgramId={WAVE_PROGRAM_ID}&state=open&sortBy=updatedAt"
BROWSER_HEADERS = {"Accept": "*/*", "Origin": "https://www.drips.network", "Referer": "https://www.drips.network/"}
DISCORD_BOT_TOKEN = os.environ["DISCORD_BOT_TOKEN"]
DISCORD_CHANNEL_ID = int(os.environ["DISCORD_CHANNEL_ID"])
APPLICATION_TEXT = os.environ.get("APPLICATION_TEXT", "Hello, can I work on this to implement this fix?")
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", 120))
MIN_POLL_SECONDS = 120
PAGE_REFRESH_SECONDS = 480
AUTO_WITHDRAW_MINUTES = int(os.environ.get("AUTO_WITHDRAW_MINUTES", 45))


def application_url(issue_id): return f"{API}/wave-programs/{WAVE_PROGRAM_ID}/issues/{issue_id}/applications"
def withdraw_url(issue_id, app_id): return f"{application_url(issue_id)}/{app_id}/withdraw"
def env_is_true(name, default=False): return os.environ.get(name, str(default)).strip().lower() in ("true", "1", "yes")
def env_csv_with_defaults(name, defaults):
    values = defaults + os.environ.get(name, "").split(",")
    return {value.strip().lower() for value in values if value.strip()}


AUTO_APPLY = env_is_true("AUTO_APPLY")
MAX_AUTO_APPLY_PER_POLL = int(os.environ.get("MAX_AUTO_APPLY_PER_POLL", 3))
MAX_AUTO_APPLY_PER_REPO = int(os.environ.get("MAX_AUTO_APPLY_PER_REPO", 3))
AUTO_APPLY_SKIP_BACKLOG = env_is_true("AUTO_APPLY_SKIP_BACKLOG", True)
AUTO_APPLY_ACCOUNTS_PER_ISSUE = int(os.environ.get("AUTO_APPLY_ACCOUNTS_PER_ISSUE", 1))
BLOCKED_REPOS = env_csv_with_defaults("BLOCKED_REPOS", ["Consulting-Manao/tansu"])
BLOCKED_OWNERS = env_csv_with_defaults("BLOCKED_OWNERS", [])
BLOCKED_MAINTAINERS = env_csv_with_defaults("BLOCKED_MAINTAINERS", ["tupai"])
BLOCK_DEBUG = env_is_true("BLOCK_DEBUG")
DATA_DIR = Path(os.environ.get("DATA_DIR", Path(__file__).parent))
DATA_DIR.mkdir(parents=True, exist_ok=True)
SEEN_FILE, PENDING_FILE = DATA_DIR / "seen_issues.json", DATA_DIR / "pending_applications.json"
BLOCK_CHECKS_FILE = DATA_DIR / "blocked_issue_checks.json"


@dataclass
class Account:
    name: str
    state_file: Path
    application_text: str
    auto_apply: bool
    browser_context: BrowserContext | None = None
    last_page_refresh: float = 0.0
    session_dead: bool = False
    dead_announced: bool = False


def load_accounts():
    names = [name.strip() for name in os.environ.get("ACCOUNTS", "").split(",") if name.strip()] or ["default"]
    accounts = []
    for name in names:
        suffix = name.upper()
        state = DATA_DIR / ("auth_state.json" if name == "default" else f"auth_state_{name}.json")
        accounts.append(Account(name, state, os.environ.get(f"APPLICATION_TEXT_{suffix}", APPLICATION_TEXT), env_is_true(f"AUTO_APPLY_{suffix}", AUTO_APPLY)))
    return accounts


ACCOUNTS = load_accounts()
client = discord.Client(intents=discord.Intents.default())
_lookup_warned = set()
_blocked_pending_logged = set()
_block_debug_logged = False


class AllSessionsDead(Exception): pass


def get_account(name): return next((account for account in ACCOUNTS if account.name == name), None)
def load_seen(): return set(json.loads(SEEN_FILE.read_text())) if SEEN_FILE.exists() else set()
def save_seen(seen): SEEN_FILE.write_text(json.dumps(sorted(seen)))
def save_pending(pending): PENDING_FILE.write_text(json.dumps(pending))
def load_block_checks(): return json.loads(BLOCK_CHECKS_FILE.read_text()) if BLOCK_CHECKS_FILE.exists() else {}
def save_block_checks(checks): BLOCK_CHECKS_FILE.write_text(json.dumps(checks))
BLOCK_CHECKS = load_block_checks()


def repo_full_name(repo):
    full_name = repo.get("gitHubRepoFullName", "").strip()
    if full_name: return full_name
    path = urlparse(repo.get("gitHubRepoUrl", "")).path.strip("/")
    parts = path.split("/")
    return f"{parts[0]}/{parts[1].removesuffix('.git')}" if len(parts) >= 2 else ""


def collected_usernames(value, key=""):
    names, key_matches = set(), any(word in key.lower() for word in ("login", "username", "owner", "maintainer", "author", "creator"))
    if isinstance(value, dict):
        for child_key, child_value in value.items(): names.update(collected_usernames(child_value, child_key))
    elif isinstance(value, list):
        for child in value: names.update(collected_usernames(child, key))
    elif key_matches and isinstance(value, str):
        names.add(value.strip().lower())
    return names


def block_reason(full_name, usernames):
    repo = full_name.lower()
    if any(fnmatchcase(repo, pattern) for pattern in BLOCKED_REPOS): return "repo"
    owner = repo.split("/", 1)[0] if "/" in repo else ""
    if owner in BLOCKED_OWNERS or owner in BLOCKED_MAINTAINERS: return "owner"
    name = next((name for name in sorted(usernames) if name in BLOCKED_MAINTAINERS), None)
    return f"maintainer:{name}" if name else ""


def block_check_record(issue):
    repo = issue.get("repo") if isinstance(issue.get("repo"), dict) else {}
    full_name = repo_full_name(repo)
    return {"repo": full_name, "usernames": sorted(collected_usernames(issue))}


def is_blocked(issue):
    record = block_check_record(issue)
    reason = block_reason(record["repo"], set(record["usernames"]))
    return bool(reason), reason


def remember_block_check(issue):
    record = block_check_record(issue)
    BLOCK_CHECKS[str(issue["id"])] = record
    save_block_checks(BLOCK_CHECKS)
    return record


def blocked_issue_reason(issue_id):
    record = BLOCK_CHECKS.get(str(issue_id))
    if record is None:
        if issue_id not in _lookup_warned:
            _lookup_warned.add(issue_id)
            print(f"[blocked-warn] no block-check record for issue {issue_id}; allowing legacy button")
        return ""
    return block_reason(record.get("repo", ""), set(record.get("usernames", [])))


# Self-checks: exact Consulting-Manao/tansu -> repo; mixed case -> repo;
# BLOCKED_OWNERS=consulting-manao with Consulting-Manao/other -> owner;
# nested {"author": {"login": "tupai"}} -> maintainer:tupai; another/repo
# with another user -> not blocked.


def migrate_data_file(name):
    legacy = Path(__file__).parent / name
    target = DATA_DIR / name
    if legacy != target and legacy.exists() and not target.exists():
        target.write_bytes(legacy.read_bytes())
        print(f"[persistence] copied {name} to {target}")


def load_pending():
    if not PENDING_FILE.exists(): return {}
    pending = json.loads(PENDING_FILE.read_text())
    if pending and any("application_id" in value for value in pending.values() if isinstance(value, dict)):
        name = "default" if get_account("default") else ACCOUNTS[0].name
        pending = {name: pending}
        save_pending(pending)
        print(f"[persistence] migrated pending applications to account '{name}'")
    return pending


def seed_state_file(account):
    suffix = "" if account.name == "default" else f"_{account.name.upper()}"
    encoded, force = os.environ.get(f"AUTH_STATE_B64{suffix}"), env_is_true(f"FORCE_RESEED{suffix}")
    replacing = force and account.state_file.exists()
    if not encoded or (account.state_file.exists() and not force):
        if force and not encoded: print(f"[error:{account.name}] FORCE_RESEED is set but AUTH_STATE_B64 is not set")
        return
    try:
        state = json.loads(base64.b64decode(encoded, validate=True).decode("utf-8"))
        if not isinstance(state, dict) or "cookies" not in state: raise ValueError('decoded JSON does not contain a "cookies" key')
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as error:
        print(f"[error:{account.name}] AUTH_STATE_B64 could not seed {account.state_file}: {error}")
        return
    account.state_file.write_text(json.dumps(state))
    if replacing: print(f"[session:{account.name}] FORCE_RESEED replaced {account.state_file}")
    print(f"[session:{account.name}] seeded {account.state_file}")


async def save_session_state(account):
    with tempfile.NamedTemporaryFile(mode="w", dir=account.state_file.parent, prefix=f".{account.state_file.name}.", suffix=".tmp", delete=False) as temp:
        temp_path = Path(temp.name)
    try:
        await account.browser_context.storage_state(path=str(temp_path))
        os.replace(temp_path, account.state_file)
    finally:
        if temp_path.exists(): temp_path.unlink()


def state_file_status(account):
    try: modified = time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(account.state_file.stat().st_mtime))
    except FileNotFoundError: modified = "missing"
    return f"STATE_FILE={account.state_file} modified={modified}"


async def announce_dead(account):
    account.session_dead = True
    if account.dead_announced: return
    account.dead_announced = True
    print(f"[error:{account.name}] Drips session expired. {state_file_status(account)}")
    channel = client.get_channel(DISCORD_CHANNEL_ID)
    if channel:
        command = "python login_setup.py" if account.name == "default" else f"python login_setup.py {account.name}"
        await channel.send(f"⚠️ Drips session expired for **{account.name}**; this account is paused. Run `{command}` and restart the bot.")


async def refresh_session_via_page(account):
    page = await account.browser_context.new_page()
    try:
        await page.goto(ISSUES_PAGE_URL, wait_until="domcontentloaded", timeout=30000)
        try: await page.wait_for_load_state("networkidle", timeout=5000)
        except Exception: pass
        if "login" in page.url or "signin" in page.url: return False
    finally: await page.close()
    await save_session_state(account)
    account.last_page_refresh = time.time()
    return True


async def authed(account, method, url, **kwargs):
    response = await getattr(account.browser_context.request, method)(url, **kwargs)
    if response.status != 401: return response
    if not await refresh_session_via_page(account):
        await announce_dead(account)
        return response
    response = await getattr(account.browser_context.request, method)(url, **kwargs)
    if response.status == 401: await announce_dead(account)
    return response


async def refresh_due_accounts():
    refreshed = False
    for account in ACCOUNTS:
        if account.session_dead or time.time() - account.last_page_refresh <= PAGE_REFRESH_SECONDS: continue
        if refreshed: await asyncio.sleep(2)
        print(f"[poll] refreshing session for {account.name}...")
        if not await refresh_session_via_page(account): await announce_dead(account)
        refreshed = True


async def apply_to_issue(account, issue_id, title):
    if account.session_dead: return False, "Session expired", None
    reason = blocked_issue_reason(issue_id)
    if reason:
        print(f"[blocked] {title} ({BLOCK_CHECKS[str(issue_id)].get('repo') or 'unknown'}) reason={reason}")
        return False, "Blocked", None
    pending = load_pending()
    if issue_id in pending.get(account.name, {}): return False, "Already applied", None
    try:
        response = await authed(account, "post", application_url(issue_id), data=json.dumps({"applicationText": account.application_text}), headers={**BROWSER_HEADERS, "Content-Type": "application/json"})
        if response.status in (200, 201):
            body, app_id = await response.json(), None
            app_id = body.get("id") or body.get("applicationId")
            if app_id:
                pending.setdefault(account.name, {})[issue_id] = {"application_id": app_id, "applied_at": time.time(), "title": title}
                save_pending(pending)
            else: print(f"[apply-warn:{account.name}] no application id in response")
            return True, "Applied", app_id
        if response.status == 401: await announce_dead(account); return False, "Session expired", None
        print(f"[apply-error:{account.name}] HTTP {response.status}")
        return False, f"Failed ({response.status})", None
    except Exception as error:
        print(f"[apply-error:{account.name}] exception: {type(error).__name__}")
        return False, "Failed", None


class ApplyView(discord.ui.View):
    def __init__(self, issue_id, title):
        super().__init__(timeout=None)
        self.issue_id, self.title = issue_id, title
        for account in ACCOUNTS:
            if not account.session_dead: self.add_item(self.make_button(account))

    def make_button(self, account):
        button = discord.ui.Button(label=f"Apply as {account.name}", style=discord.ButtonStyle.green, custom_id=f"apply:{account.name}:{self.issue_id}")
        async def callback(interaction):
            if account.session_dead:
                await interaction.response.send_message(f"Session expired for {account.name}.", ephemeral=True)
                return
            button.disabled, button.label = True, f"Applying ({account.name})..."
            await interaction.response.edit_message(view=self)
            ok, label, _ = await apply_to_issue(account, self.issue_id, self.title)
            button.label, button.style = (f"Applied ✅ ({account.name})", discord.ButtonStyle.gray) if ok else (label, discord.ButtonStyle.red)
            await interaction.edit_original_response(view=self)
        button.callback = callback
        return button

    def button_for(self, name): return next((button for button in self.children if button.custom_id.startswith(f"apply:{name}:")), None)


def applications_url(issue_id, page): return f"{application_url(issue_id)}?page={page}&limit=100&waveId=current&sortBy=createdAt&sortOrder=asc"


async def review_application(channel, account, issue_id, info):
    age = (time.time() - info["applied_at"]) / 60
    if age < AUTO_WITHDRAW_MINUTES: return False
    reason = blocked_issue_reason(issue_id)
    if reason:
        key = (account.name, issue_id)
        if key not in _blocked_pending_logged:
            _blocked_pending_logged.add(key)
            print(f"[blocked] pending application '{info['title']}' ({BLOCK_CHECKS[str(issue_id)].get('repo') or 'unknown'}) reason={reason}; leaving it alone")
        return False
    try:
        found = None
        for page in range(1, 11):
            response = await authed(account, "get", applications_url(issue_id, page))
            if response.status != 200: return age > 360
            body = await response.json()
            found = next((app for app in body.get("data", []) if app.get("id") == info["application_id"]), None)
            if found or not body.get("pagination", {}).get("hasNextPage"): break
        if found is None or found.get("removedAt") or found.get("status") != "pending": return True
        response = await authed(account, "post", withdraw_url(issue_id, info["application_id"]), headers=BROWSER_HEADERS)
        if response.status in (200, 201, 204):
            await channel.send(f"↩️ **{account.name}** auto-withdrew **{info['title']}** after {AUTO_WITHDRAW_MINUTES} min.")
            print(f"[withdraw:{account.name}] withdrew '{info['title']}'")
            return True
        print(f"[withdraw-error:{account.name}] HTTP {response.status}")
    except Exception as error: print(f"[withdraw-error:{account.name}] exception: {type(error).__name__}")
    return age > 360


async def withdraw_check_loop(channel):
    while not client.is_closed():
        await asyncio.sleep(60)
        pending, changed = load_pending(), False
        for account in ACCOUNTS:
            if account.session_dead: continue
            entries = pending.get(account.name, {})
            for issue_id, info in list(entries.items()):
                if await review_application(channel, account, issue_id, info): del entries[issue_id]; changed = True
            if not entries and account.name in pending: del pending[account.name]; changed = True
        if changed: save_pending(pending)


def should_notify(issue):
    blocked, reason = is_blocked(issue)
    if blocked:
        repo = block_check_record(issue)["repo"] or "unknown"
        print(f"[blocked] {issue.get('title', 'Untitled issue')} ({repo}) reason={reason}")
        return False
    return issue.get("state") == "open" and not (issue.get("gitHubClosedAt") or issue.get("completedAt") or issue.get("resolvedInWave")) and issue.get("assignedApplicant") is None


async def fetch_issues():
    for account in ACCOUNTS:
        if account.session_dead: continue
        response = await authed(account, "get", ISSUES_API_URL)
        if account.session_dead: continue
        data = await response.json()
        return data.get("data", data if isinstance(data, list) else []), account
    raise AllSessionsDead()


async def poll_once(channel, seen, skip_backlog):
    global _block_debug_logged
    await refresh_due_accounts()
    if all(account.session_dead for account in ACCOUNTS): raise AllSessionsDead()
    issues, reader = await fetch_issues()
    print(f"[poll] {len(issues)} issues fetched (via {reader.name})")
    counts = {account.name: 0 for account in ACCOUNTS}
    repo_counts = {account.name: {} for account in ACCOUNTS}
    attempts = 0
    for issue in issues:
        if BLOCK_DEBUG and not _block_debug_logged:
            repo = issue.get("repo") if isinstance(issue.get("repo"), dict) else {}
            print(f"[block-debug] issue keys={sorted(issue)} repo keys={sorted(repo)}")
            _block_debug_logged = True
        issue_id = issue["id"]
        if issue_id in seen: continue
        seen.add(issue_id)
        remember_block_check(issue)
        if not should_notify(issue): continue
        title, repo = issue.get("title", "Untitled issue"), issue.get("repo", {})
        repo_url = repo.get("gitHubRepoUrl", "")
        repo_name = repo.get("gitHubRepoFullName") or repo_url or "unknown"
        number = issue.get("gitHubIssueNumber", "")
        embed = discord.Embed(title=title, url=f"{repo_url}/issues/{number}" if repo_url and number else None, description=f"Repo: **{repo.get('gitHubRepoFullName', 'unknown repo')}** · Points: **{issue.get('points', '?')}**", color=0x58C165)
        print(f"[new] {title}")
        view = ApplyView(issue_id, title)
        message = await channel.send(embed=embed, view=view)
        if skip_backlog: continue
        applied, pending = 0, load_pending()
        for account in ACCOUNTS:
            if applied >= AUTO_APPLY_ACCOUNTS_PER_ISSUE: break
            if account.session_dead or not account.auto_apply or issue_id in pending.get(account.name, {}): continue
            if counts[account.name] >= MAX_AUTO_APPLY_PER_POLL:
                print(f"[auto-apply:{account.name}] poll cap reached; skipping {title}"); continue
            repo_count = repo_counts[account.name].get(repo_name, 0)
            if repo_count >= MAX_AUTO_APPLY_PER_REPO:
                print(f"[auto-apply:{account.name}] repo cap reached for {repo_name} ({repo_count}/{MAX_AUTO_APPLY_PER_REPO}), skipping {title}"); continue
            if attempts: await asyncio.sleep(2)
            attempts += 1; counts[account.name] += 1
            print(f"[auto-apply:{account.name}] {title}")
            ok, label, _ = await apply_to_issue(account, issue_id, title)
            if ok:
                applied += 1; repo_counts[account.name][repo_name] = repo_count + 1; pending = load_pending()
                button = view.button_for(account.name)
                if button: button.disabled, button.label, button.style = True, f"Applied ✅ ({account.name})", discord.ButtonStyle.gray; await message.edit(view=view)
            else: await channel.send(f"⚠️ Auto-apply failed for **{title}** as **{account.name}**: {label}. You can retry with that account's Apply button.")
    save_seen(seen)
    for account in ACCOUNTS:
        if not account.session_dead: await save_session_state(account)
    return seen


async def poll_loop(channel):
    seen, skip_backlog = load_seen(), AUTO_APPLY_SKIP_BACKLOG and not load_seen()
    while not client.is_closed():
        try: seen = await poll_once(channel, seen, skip_backlog); skip_backlog = False
        except AllSessionsDead: print("[error] every account session is dead, stopping"); break
        except Exception as error: print(f"[warn] cycle failed: {type(error).__name__}")
        await asyncio.sleep(max(POLL_SECONDS, MIN_POLL_SECONDS))


@client.event
async def on_ready():
    channel = client.get_channel(DISCORD_CHANNEL_ID)
    if channel is None: print(f"[error] Could not find channel {DISCORD_CHANNEL_ID}"); return
    print(f"[poll] watching #{channel.name} with accounts: {', '.join(a.name for a in ACCOUNTS)}")
    client.loop.create_task(withdraw_check_loop(channel)); client.loop.create_task(poll_loop(channel))


async def main():
    if len(ACCOUNTS) > 5: print("[error] Discord supports at most 5 account buttons; refusing to start"); return
    migrate_data_file("seen_issues.json"); migrate_data_file("pending_applications.json")
    for account in ACCOUNTS: seed_state_file(account)
    auto = ",".join(f"{a.name}:{'on' if a.auto_apply else 'off'}" for a in ACCOUNTS)
    print(
        f"[config] accounts={','.join(a.name for a in ACCOUNTS)} "
        f"auto_apply={{{auto}}} cap_per_poll={MAX_AUTO_APPLY_PER_POLL} "
        f"cap_per_repo={MAX_AUTO_APPLY_PER_REPO} "
        f"accounts_per_issue={AUTO_APPLY_ACCOUNTS_PER_ISSUE} "
        f"skip_backlog={'true' if AUTO_APPLY_SKIP_BACKLOG else 'false'}"
    )
    if any(not account.state_file.exists() for account in ACCOUNTS):
        for account in ACCOUNTS:
            if not account.state_file.exists(): print(f"[error:{account.name}] no saved session at {account.state_file}")
        return
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        for account in ACCOUNTS: account.browser_context = await browser.new_context(storage_state=str(account.state_file))
        async with client: await client.start(DISCORD_BOT_TOKEN)


if __name__ == "__main__": asyncio.run(main())
