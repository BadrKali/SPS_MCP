"""Auth0 token acquisition for SPS Commerce.

Flow (public SPA client, PKCE only; device-code and password grants are disabled):
  1. `login()` opens a real Chromium window (persistent profile) on commerce.spscommerce.com.
     The user signs in. We capture the response of POST auth.spscommerce.com/oauth/token,
     which carries access_token + refresh_token (scope offline_access).
  2. `get_token()` returns a cached access token; when it is near expiry it tries, in order:
     refresh_token grant -> headless silent login (Auth0 SSO cookie in the persistent profile)
     -> raises NeedsLogin so the caller can run `login()` with a visible window.
Tokens are stored in ~/.config/sps-mcp/tokens.json (chmod 600).
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional

import httpx

AUTH_DOMAIN = "https://auth.spscommerce.com"
CLIENT_ID = "XgViZevTMNFIioUlf8VyCWADisj1c6xN"
APP_URL = "https://commerce.spscommerce.com/"
CONFIG_DIR = Path(os.environ.get("SPS_MCP_HOME", Path.home() / ".config" / "sps-mcp"))
TOKEN_FILE = CONFIG_DIR / "tokens.json"
PROFILE_DIR = CONFIG_DIR / "browser-profile"
REFRESH_MARGIN = 120  # seconds before exp at which we refresh


class NeedsLogin(Exception):
    """Raised when no valid token can be obtained without user interaction."""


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


def _save(t: Tokens) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = TOKEN_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(t)))
    os.chmod(tmp, 0o600)
    tmp.replace(TOKEN_FILE)


def load() -> Optional[Tokens]:
    try:
        d = json.loads(TOKEN_FILE.read_text())
        return Tokens(**{k: d.get(k) for k in ("access_token", "refresh_token", "expires_at", "id_token")})
    except Exception:
        return None


def _from_token_response(d: dict, previous: Optional[Tokens] = None) -> Tokens:
    t = Tokens(
        access_token=d["access_token"],
        refresh_token=d.get("refresh_token") or (previous.refresh_token if previous else None),
        expires_at=time.time() + int(d.get("expires_in", 3600)),
        id_token=d.get("id_token"),
    )
    _save(t)
    return t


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
    return _from_token_response(r.json(), previous=t)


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


def _browser_login(headless: bool, timeout_s: int) -> Tokens:
    """Drive commerce.spscommerce.com in Chromium and capture the Auth0 token exchange."""
    from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

    _ensure_chromium()
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    captured: dict = {}
    with sync_playwright() as p:
        try:
            ctx = p.chromium.launch_persistent_context(
                str(PROFILE_DIR),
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
    return _from_token_response(captured, previous=load())


def logout() -> None:
    """Forget the stored tokens and the browser session so the next login asks for credentials
    again (needed to switch to another SPS user / organization)."""
    import shutil
    try:
        TOKEN_FILE.unlink()
    except FileNotFoundError:
        pass
    shutil.rmtree(PROFILE_DIR, ignore_errors=True)


def login(timeout_s: int = 300, switch_account: bool = False) -> Tokens:
    """Interactive login in a visible browser window. switch_account=True first forgets the
    current session so the login page asks for credentials instead of silently re-using it."""
    if switch_account:
        logout()
    return _browser_login(headless=False, timeout_s=timeout_s)


def silent_login(timeout_s: int = 45) -> Tokens:
    """Headless login relying on the Auth0 SSO cookie saved in the persistent profile."""
    return _browser_login(headless=True, timeout_s=timeout_s)


def get_token(allow_browser: bool = True) -> Tokens:
    t = load()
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
    raise NeedsLogin("; ".join(errors) or "not logged in")


def status() -> dict:
    t = load()
    if not t:
        return {"logged_in": False, "token_file": str(TOKEN_FILE)}
    c = t.claims()
    return {
        "logged_in": True,
        "valid": t.valid,
        "seconds_left": int(t.seconds_left),
        "has_refresh_token": bool(t.refresh_token),
        "org_name": c.get("http://sps/org-name"),
        "org_id": c.get("http://sps/org-id"),
        "user_id": c.get("http://sps/user-id"),
        "token_file": str(TOKEN_FILE),
    }
