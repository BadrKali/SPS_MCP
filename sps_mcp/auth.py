"""Auth0 token acquisition for SPS Commerce.

Flow (public SPA client, PKCE only; device-code and password grants are disabled):
  1. `login()` opens a real Chromium window (persistent profile) on commerce.spscommerce.com.
     The user signs in. We capture the response of POST auth.spscommerce.com/oauth/token,
     which carries access_token + refresh_token (scope offline_access).
  2. `get_token()` returns a cached access token; when it is near expiry it tries, in order:
     refresh_token grant -> headless silent login (Auth0 SSO cookie in the persistent profile)
     -> raises NeedsLogin so the caller can run `login()` with a visible window.
Several SPS accounts (one per organization) can be saved side by side. Each lives in
~/.config/sps-mcp/accounts/<slug>/ with its own tokens.json (chmod 600) and its own Chromium
profile, so logging in to one never signs another out. Which account is *active* is state of this
process only: every Claude session runs its own server process, so sessions can work on different
accounts at the same time. A new process picks its account from, in order: the SPS_ACCOUNT
environment variable, the account last used from the same working directory (bindings.json), or
the only saved account. With several accounts and none of those, the caller must choose one.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional

import httpx

AUTH_DOMAIN = "https://auth.spscommerce.com"
CLIENT_ID = "XgViZevTMNFIioUlf8VyCWADisj1c6xN"
APP_URL = "https://commerce.spscommerce.com/"
CONFIG_DIR = Path(os.environ.get("SPS_MCP_HOME", Path.home() / ".config" / "sps-mcp"))
ACCOUNTS_DIR = CONFIG_DIR / "accounts"
BINDINGS_FILE = CONFIG_DIR / "bindings.json"
REFRESH_MARGIN = 120  # seconds before exp at which we refresh

_active: Optional[str] = None  # slug of the account this process works on
_active_resolved = False


class NeedsLogin(Exception):
    """Raised when no valid token can be obtained without user interaction."""


class AccountError(Exception):
    """Raised when the account to use is unknown, ambiguous or not chosen yet."""


@dataclass
class Tokens:
    access_token: str
    refresh_token: Optional[str]
    expires_at: float
    id_token: Optional[str] = None

    @property
    def seconds_left(self) -> float:
        return self.expires_at - time.time()

    @property
    def valid(self) -> bool:
        return self.seconds_left > REFRESH_MARGIN

    def claims(self) -> dict:
        try:
            import base64
            payload = self.access_token.split(".")[1]
            payload += "=" * (-len(payload) % 4)
            return json.loads(base64.urlsafe_b64decode(payload))
        except Exception:
            return {}


# ---------------------------------------------------------------- accounts
def _token_file(slug: str) -> Path:
    return ACCOUNTS_DIR / slug / "tokens.json"


def _profile_dir(slug: str) -> Path:
    return ACCOUNTS_DIR / slug / "browser-profile"


def _slug_for(t: Tokens) -> str:
    c = t.claims()
    name = c.get("http://sps/org-name") or c.get("http://sps/org-id") or c.get("http://sps/user-id") or "account"
    return re.sub(r"[^a-z0-9]+", "-", str(name).lower()).strip("-")[:48] or "account"


def _migrate_legacy() -> None:
    """Move the single-account layout (tokens.json + browser-profile at the top level) into
    accounts/<slug>/. Without a token the profile's organization is unknown, so it is left alone."""
    legacy = CONFIG_DIR / "tokens.json"
    if not legacy.is_file():
        return
    try:
        d = json.loads(legacy.read_text())
        t = Tokens(**{k: d.get(k) for k in ("access_token", "refresh_token", "expires_at", "id_token")})
        slug = _slug_for(t)
        (ACCOUNTS_DIR / slug).mkdir(parents=True, exist_ok=True)
        if _token_file(slug).exists():
            return  # already migrated by another process; keep the newer copy
        legacy.replace(_token_file(slug))
        old_profile = CONFIG_DIR / "browser-profile"
        if old_profile.is_dir() and not _profile_dir(slug).exists():
            old_profile.replace(_profile_dir(slug))
    except Exception:
        pass


def list_accounts() -> list[dict]:
    """Every saved account: slug, organization, token state and whether it is this session's."""
    _migrate_legacy()
    out = []
    if not ACCOUNTS_DIR.is_dir():
        return out
    for d in sorted(ACCOUNTS_DIR.iterdir()):
        if d.name.startswith(".") or not _token_file(d.name).is_file():
            continue
        t = load(d.name)
        c = t.claims() if t else {}
        out.append({
            "account": d.name,
            "org_name": c.get("http://sps/org-name"),
            "org_id": c.get("http://sps/org-id"),
            "user_id": c.get("http://sps/user-id"),
            "token_valid": bool(t and t.valid),
            "has_refresh_token": bool(t and t.refresh_token),
            "active_in_this_session": d.name == _active,
        })
    return out


def resolve(account: str) -> str:
    """Slug of the saved account matching an exact slug or a unique fragment of slug / org name."""
    accounts = list_accounts()
    key = account.strip().lower()
    hits = [a for a in accounts if a["account"] == key]
    if not hits:
        hits = [a for a in accounts if key in a["account"] or key in (a["org_name"] or "").lower()]
    if len(hits) != 1:
        names = [a["account"] for a in (hits or accounts)]
        raise AccountError(f"account '{account}' matched {len(hits)} saved accounts: {names}")
    return hits[0]["account"]


def _bindings() -> dict:
    try:
        return json.loads(BINDINGS_FILE.read_text())
    except Exception:
        return {}


def _write_bindings(b: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = BINDINGS_FILE.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(b, indent=1))
    tmp.replace(BINDINGS_FILE)


def use_account(account: str, remember: bool = True) -> str:
    """Make a saved account the active one for this process. remember=True also records it as
    the default for sessions started from the current working directory."""
    global _active, _active_resolved
    slug = resolve(account)
    _active, _active_resolved = slug, True
    if remember:
        b = _bindings()
        if b.get(os.getcwd()) != slug:
            b[os.getcwd()] = slug
            _write_bindings(b)
    return slug


def active(required: bool = True) -> Optional[str]:
    """Slug of this process's account, choosing a default on first use (see module docstring)."""
    global _active, _active_resolved
    if not _active_resolved:
        _active_resolved = True
        slugs = [a["account"] for a in list_accounts()]
        env = os.environ.get("SPS_ACCOUNT", "").strip()
        bound = _bindings().get(os.getcwd())
        if env:
            _active = resolve(env)
        elif bound in slugs:
            _active = bound
        elif len(slugs) == 1:
            _active = slugs[0]
    if _active and not _token_file(_active).is_file():
        _active = None  # logged out from another session
    if _active is None and required:
        slugs = [a["account"] for a in list_accounts()]
        if not slugs:
            raise NeedsLogin("no SPS account saved yet")
        raise AccountError(f"no SPS account chosen for this session; saved accounts: {slugs}. "
                           "Pick one with sps_use_account.")
    return _active


def _save(t: Tokens, slug: str) -> None:
    f = _token_file(slug)
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(asdict(t)))
    os.chmod(tmp, 0o600)
    tmp.replace(f)


def load(slug: Optional[str] = None) -> Optional[Tokens]:
    """Stored tokens of one account (default: the active one), or None."""
    try:
        slug = slug or active(required=False)
        if not slug:
            return None
        d = json.loads(_token_file(slug).read_text())
        return Tokens(**{k: d.get(k) for k in ("access_token", "refresh_token", "expires_at", "id_token")})
    except Exception:
        return None


def _tokens_from(d: dict, previous: Optional[Tokens] = None) -> Tokens:
    return Tokens(
        access_token=d["access_token"],
        refresh_token=d.get("refresh_token") or (previous.refresh_token if previous else None),
        expires_at=time.time() + int(d.get("expires_in", 3600)),
        id_token=d.get("id_token"),
    )


def refresh(t: Tokens) -> Tokens:
    if not t.refresh_token:
        raise NeedsLogin("no refresh token stored")
    r = httpx.post(
        f"{AUTH_DOMAIN}/oauth/token",
        json={"grant_type": "refresh_token", "client_id": CLIENT_ID, "refresh_token": t.refresh_token},
        timeout=30,
    )
    if r.status_code != 200:
        raise NeedsLogin(f"refresh failed: {r.status_code} {r.text[:200]}")
    new = _tokens_from(r.json(), previous=t)
    _save(new, active())
    return new


def _ensure_chromium() -> None:
    """Download Playwright's Chromium on first use (Mac/Windows need nothing else;
    Linux additionally needs libnspr4 libnss3 libasound2 from the distro)."""
    import subprocess
    import sys
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        if os.path.exists(p.chromium.executable_path):
            return
    subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _browser_capture(profile_dir: Path, headless: bool, timeout_s: int) -> dict:
    """Drive commerce.spscommerce.com in Chromium (with the given persistent profile) and return
    the captured Auth0 token response."""
    from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

    _ensure_chromium()
    profile_dir.mkdir(parents=True, exist_ok=True)
    captured: dict = {}
    with sync_playwright() as p:
        try:
            ctx = p.chromium.launch_persistent_context(
                str(profile_dir),
                headless=headless,
                viewport={"width": 1200, "height": 900},
                args=["--disable-blink-features=AutomationControlled"],
            )
        except Exception as e:  # typically missing shared libs on Linux
            raise NeedsLogin(
                "could not start Chromium: " + str(e).splitlines()[0]
                + " (on Linux run: sudo apt-get install -y libnspr4 libnss3 libasound2t64)"
            )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        def on_response(resp):
            if captured:
                return
            try:
                if resp.url.startswith(f"{AUTH_DOMAIN}/oauth/token") and resp.status == 200:
                    body = resp.json()
                    if body.get("access_token"):
                        captured.update(body)
            except Exception:
                pass

        def on_request(req):
            # backup: a bearer already attached to an API call (e.g. token restored from storage)
            if captured:
                return
            auth = req.headers.get("authorization", "")
            if "api.spscommerce.com" in req.url and auth.lower().startswith("bearer "):
                captured["access_token"] = auth.split(" ", 1)[1]
                captured["expires_in"] = 3000

        ctx.on("response", on_response)
        ctx.on("request", on_request)
        page.goto(APP_URL, wait_until="domcontentloaded")
        deadline = time.time() + timeout_s
        while not captured and time.time() < deadline:
            try:
                page.wait_for_timeout(500)
            except PWTimeout:
                pass
            except Exception:
                break
        # give the SPA a moment to persist its session before closing
        try:
            page.wait_for_timeout(1500)
        except Exception:
            pass
        ctx.close()
    if not captured:
        raise NeedsLogin("login window closed or timed out before a token was captured")
    return captured


def logout(account: str = "") -> str:
    """Forget one saved account (default: the active one): its tokens and its browser session.
    Other accounts are untouched. Returns the removed slug."""
    global _active
    slug = resolve(account) if account else active()
    shutil.rmtree(ACCOUNTS_DIR / slug, ignore_errors=True)
    b = _bindings()
    kept = {k: v for k, v in b.items() if v != slug}
    if kept != b:
        _write_bindings(kept)
    if _active == slug:
        _active = None
    return slug


def login(timeout_s: int = 300, add_account: bool = False, account: str = "") -> Tokens:
    """Interactive login in a visible browser window; the account becomes this process's active one.
    Default: re-authenticate the active account in its own browser profile. account=<saved name>
    does the same for another saved account. add_account=True (or nothing saved/active yet) uses a
    fresh browser profile so the login page asks for credentials; the account that signs in is
    saved next to the existing ones, which stay logged in."""
    _migrate_legacy()
    expected = resolve(account) if account else (None if add_account else active(required=False))
    pending = None
    if expected:
        profile = _profile_dir(expected)
    else:
        pending = profile = ACCOUNTS_DIR / f".pending-{os.getpid()}-{int(time.time())}"
    try:
        captured = _browser_capture(profile, headless=False, timeout_s=timeout_s)
    except BaseException:
        if pending:
            shutil.rmtree(pending, ignore_errors=True)
        raise
    t = _tokens_from(captured)
    slug = _slug_for(t)
    if not t.refresh_token:
        prev = load(slug)
        t.refresh_token = prev.refresh_token if prev else None
    if profile != _profile_dir(slug):
        # new account, or a saved profile that ended up signed in to a different organization:
        # the browser session now belongs to `slug`
        (ACCOUNTS_DIR / slug).mkdir(parents=True, exist_ok=True)
        shutil.rmtree(_profile_dir(slug), ignore_errors=True)
        profile.replace(_profile_dir(slug))
    _save(t, slug)
    use_account(slug)
    return t


def silent_login(timeout_s: int = 45) -> Tokens:
    """Headless login of the active account, relying on the Auth0 SSO cookie in its profile."""
    slug = active()
    t = _tokens_from(_browser_capture(_profile_dir(slug), headless=True, timeout_s=timeout_s), previous=load(slug))
    if _slug_for(t) != slug:
        raise NeedsLogin(f"browser session of '{slug}' now belongs to another organization")
    _save(t, slug)
    return t


def get_token(allow_browser: bool = True) -> Tokens:
    slug = active()
    t = load(slug)
    if t and t.valid:
        return t
    errors = []
    if t:
        try:
            return refresh(t)
        except NeedsLogin as e:
            errors.append(str(e))
    if allow_browser:
        try:
            return silent_login()
        except Exception as e:  # playwright missing, no session, etc.
            errors.append(f"silent login: {e}")
    raise NeedsLogin(f"account '{slug}': " + ("; ".join(errors) or "not logged in"))


def status() -> dict:
    """Active account of this session plus every saved account."""
    accounts = list_accounts()  # also migrates the legacy layout
    try:
        slug = active(required=False)
    except AccountError as e:
        return {"logged_in": False, "problem": str(e), "saved_accounts": accounts}
    accounts = list_accounts()  # refresh the active flag
    t = load(slug) if slug else None
    if not t:
        return {"logged_in": False, "active_account": None, "saved_accounts": accounts,
                "hint": ("choose one with sps_use_account" if accounts else "call sps_login"),
                "config_dir": str(CONFIG_DIR)}
    c = t.claims()
    return {
        "logged_in": True,
        "active_account": slug,
        "valid": t.valid,
        "seconds_left": int(t.seconds_left),
        "has_refresh_token": bool(t.refresh_token),
        "org_name": c.get("http://sps/org-name"),
        "org_id": c.get("http://sps/org-id"),
        "user_id": c.get("http://sps/user-id"),
        "token_file": str(_token_file(slug)),
        "saved_accounts": accounts,
    }
