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

One SPS user can belong to several organizations, and a token is always scoped to one of them.
`list_orgs()` reads the user's organizations from the identity API and `use_org()` obtains a token
for another one by running the Auth0 authorize step itself with `organization=org_...` (PKCE,
normally headless thanks to the SSO cookie), so the user signs in once and then picks the org.
Each organization is still saved as its own account.

Background login: when SPS_EMAIL and SPS_PASSWORD are set (process environment, or the file
~/.config/sps-mcp/.env), every step that would need the user to sign in is done by a headless
Chromium that fills the SPS login form itself, so no window opens. SPS_TOTP_SECRET (the base32
secret of an authenticator app) lets it answer a one-time-code prompt too, and SPS_ORG names the
organization to pick on SPS's "Select your organization" page at a first login (default: the one
SPS preselects). Any other second factor
cannot be answered in the background and falls back to the visible window.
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
REDIRECT_URI = APP_URL + "auth0/callback"
AUDIENCE = "https://spscommerce.com"
SCOPE = "openid profile email offline_access"
IDENTITY = "https://id.spsc.io/identity"
CONFIG_DIR = Path(os.environ.get("SPS_MCP_HOME", Path.home() / ".config" / "sps-mcp"))
ACCOUNTS_DIR = CONFIG_DIR / "accounts"
BINDINGS_FILE = CONFIG_DIR / "bindings.json"
REFRESH_MARGIN = 120  # seconds before exp at which we refresh

ENV_FILE = CONFIG_DIR / ".env"
background_note = ""  # why the last background login attempt of login() failed, if it did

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


def _org_file(slug: str) -> Path:
    return ACCOUNTS_DIR / slug / "org.json"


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


# ---------------------------------------------------------------- background login
def _credentials() -> Optional[dict]:
    """SPS_EMAIL / SPS_PASSWORD (+ optional SPS_TOTP_SECRET, SPS_ORG) from the environment, else from
    ~/.config/sps-mcp/.env (KEY=VALUE lines). None when no email + password is configured."""
    vals: dict = {}
    try:
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip().removeprefix("export ").strip(), v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                v = v[1:-1]
            vals[k] = v
    except OSError:
        pass
    get = lambda k: os.environ.get(k) or vals.get(k) or ""
    email, password = get("SPS_EMAIL").strip(), get("SPS_PASSWORD")
    if not email or not password:
        return None
    return {"email": email, "password": password, "totp": get("SPS_TOTP_SECRET").strip(),
            "org": get("SPS_ORG").strip()}


def _account_email(slug: str) -> str:
    """Email of the user a saved account belongs to (from its id token), '' when unknown."""
    import base64
    try:
        payload = load(slug).id_token.split(".")[1]
        return str(json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))).get("email", "")).lower()
    except Exception:
        return ""


def _creds_for(slug: Optional[str]) -> Optional[dict]:
    """Environment credentials, but only for an account of that same user: several SPS users can
    be saved, and one user's password must not be tried on another user's organization."""
    creds = _credentials()
    if creds and slug and _account_email(slug) != creds["email"].lower():
        return None
    return creds


def _totp(secret: str) -> str:
    """Current 6-digit code of an authenticator-app secret (RFC 6238, SHA-1, 30 s)."""
    import base64
    import hashlib
    import hmac
    import struct
    raw = re.sub(r"[\s-]", "", secret).upper()
    key = base64.b32decode(raw + "=" * (-len(raw) % 8))
    digest = hmac.new(key, struct.pack(">Q", int(time.time()) // 30), hashlib.sha1).digest()
    at = digest[-1] & 15
    return f"{(struct.unpack('>I', digest[at:at + 4])[0] & 0x7FFFFFFF) % 1000000:06d}"


def _autofill(page, creds: dict, st: dict) -> None:
    """One step of the SPS (Auth0) login form: called on every tick of a capture loop, it fills and
    submits whatever the page currently asks for. Raises NeedsLogin when the form cannot be
    completed without the user (rejected credentials, a second factor we cannot answer)."""
    from urllib.parse import urlparse
    try:
        url = page.url
        if url.startswith(APP_URL + "select-org"):
            # SPS's own picker, shown after the password to users of several organizations
            st["where"] = "/select-org"
            button = page.query_selector("form button[type=submit]:visible")
            if not button or ("/select-org", "org") in st.setdefault("sent", set()):
                return
            want = (creds.get("org") or "").strip().lower()
            if want:  # otherwise keep the organization SPS preselects
                current = page.query_selector("#select-org_ctrl .sps-select__value")
                if not current or (current.inner_text() or "").strip().lower() != want:
                    page.click("#select-org_ctrl")
                    page.wait_for_selector("[id^='select-org-options-option-']", timeout=3000)
                    options = page.query_selector_all("[id^='select-org-options-option-']")
                    names = [(o.inner_text() or "").strip() for o in options]
                    hits = ([o for o, n in zip(options, names) if n.lower() == want]
                            or [o for o, n in zip(options, names) if want in n.lower()])
                    if len(hits) != 1:
                        raise NeedsLogin(f"organization '{creds['org']}' matched {len(hits)} of the organizations "
                                         f"SPS offers at login: {names}")
                    hits[0].click()
            st["sent"].add(("/select-org", "org"))
            button.click()
            return
        if not url.startswith(AUTH_DOMAIN + "/u/"):
            return
        path = urlparse(url).path
        st["where"] = path
        value = None
        if path.startswith("/u/login"):
            field = page.query_selector("input[name=password]:visible")
            if field:
                step, value = "password", creds["password"]
                user = page.query_selector("input[name=username]:visible")
                if user and user.is_editable() and not user.input_value():
                    user.fill(creds["email"])
            else:
                field = page.query_selector("input[name=username]:visible")
                step, value = "email", creds["email"]
        elif path.startswith("/u/mfa"):
            field = page.query_selector("input[name=code]:visible") if "otp" in path else None
            if not field or not creds.get("totp"):
                raise NeedsLogin(f"SPS asks for a second factor ({path}) that the background login cannot "
                                 "answer" + ("" if creds.get("totp") else "; set SPS_TOTP_SECRET if it is an "
                                 "authenticator app") + ", or sign in through the window")
            step, value = "code", _totp(creds["totp"])
        else:
            return
        if not field:
            return
        if (path, step) in st.setdefault("sent", set()):
            # the same form came back after we submitted it: SPS did not accept the value
            try:
                why = " ".join(page.inner_text("[id^=error-element], #prompt-alert", timeout=1000).split())
            except Exception:
                why = ""
            raise NeedsLogin(f"SPS rejected the {step} from the environment" + (f": {why}" if why else ""))
        field.fill(value)
        st["sent"].add((path, step))
        try:
            with page.expect_navigation(wait_until="domcontentloaded", timeout=20000):
                field.press("Enter")
        except Exception:
            pass
    except NeedsLogin:
        raise
    except Exception:
        return  # page navigated under us; the next tick looks again


def _stuck(st: dict) -> str:
    return f" (background login stopped at {st['where']})" if st.get("where") else ""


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


def _launch(p, profile_dir: Path, headless: bool):
    """Chromium with the given persistent profile."""
    profile_dir.mkdir(parents=True, exist_ok=True)
    try:
        return p.chromium.launch_persistent_context(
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


def _browser_capture(profile_dir: Path, headless: bool, timeout_s: int, creds: Optional[dict] = None) -> dict:
    """Drive commerce.spscommerce.com in Chromium (with the given persistent profile) and return
    the captured Auth0 token response. With `creds` the login form is filled automatically."""
    from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

    _ensure_chromium()
    captured: dict = {}
    with sync_playwright() as p:
        ctx = _launch(p, profile_dir, headless)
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
        st: dict = {}
        problem = None
        while not captured and time.time() < deadline:
            try:
                page.wait_for_timeout(500)
            except PWTimeout:
                pass
            except Exception:
                break
            if creds and not captured:
                try:
                    _autofill(page, creds, st)
                except NeedsLogin as e:
                    problem = e
                    break
        # give the SPA a moment to persist its session before closing
        try:
            page.wait_for_timeout(1500)
        except Exception:
            pass
        ctx.close()
    if problem and not captured:
        raise problem
    if not captured:
        raise NeedsLogin("login window closed or timed out before a token was captured" + _stuck(st))
    return captured


def _authorize_capture(profile_dir: Path, auth0_org: str, headless: bool, timeout_s: int,
                       creds: Optional[dict] = None) -> dict:
    """Token response for one specific organization. Runs the Auth0 authorization-code + PKCE flow
    ourselves: Chromium (with the given profile, so its SSO cookie applies) is sent to /authorize
    with `organization=<auth0_org>`, the code is read from the redirect back to the app (which is
    kept from loading), and the code is exchanged here. headless=True adds prompt=none: it succeeds
    without any user interaction or fails at once with login_required. With `creds` there is no
    prompt=none: if SPS shows its login form, it is filled automatically (still headless)."""
    import base64
    import hashlib
    import secrets
    from urllib.parse import parse_qs, urlencode, urlparse
    from playwright.sync_api import sync_playwright

    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(24)
    query = {
        "client_id": CLIENT_ID, "scope": SCOPE, "audience": AUDIENCE, "realm": "identity",
        "redirect_uri": REDIRECT_URI, "organization": auth0_org, "response_type": "code",
        "state": state, "nonce": secrets.token_urlsafe(24),
        "code_challenge": challenge, "code_challenge_method": "S256",
    }
    if headless and not creds:
        query["prompt"] = "none"

    _ensure_chromium()
    back: dict = {}
    with sync_playwright() as p:
        ctx = _launch(p, profile_dir, headless)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        def on_request(req):
            # the redirect back to the app carries the code (or the error); route handlers do not
            # see redirected requests, request events do
            if not back and req.url.startswith(REDIRECT_URI):
                back.update({k: v[0] for k, v in parse_qs(urlparse(req.url).query).items()})

        ctx.on("request", on_request)
        # keep the app itself from loading and spending the code: we exchange it below
        ctx.route(re.compile("^" + re.escape(APP_URL)), lambda route: route.abort())
        ctx.route(re.compile("^" + re.escape(AUTH_DOMAIN) + "/oauth/token"), lambda route: route.abort())
        try:
            page.goto(f"{AUTH_DOMAIN}/authorize?{urlencode(query)}", wait_until="commit")
        except Exception:
            pass  # the intercepted redirect can abort the navigation
        deadline = time.time() + timeout_s
        st: dict = {}
        problem = None
        while not back and time.time() < deadline:
            try:
                page.wait_for_timeout(500)
            except Exception:
                break  # window closed
            if creds and not back:
                try:
                    _autofill(page, creds, st)
                except NeedsLogin as e:
                    problem = e
                    break
        try:
            ctx.close()
        except Exception:
            pass
    if problem and not back:
        raise problem
    if not back:
        raise NeedsLogin("login window closed or timed out before the organization sign-in finished" + _stuck(st))
    if back.get("error"):
        raise NeedsLogin(f"{back['error']}: {back.get('error_description', '')}".strip(": "))
    if back.get("state") != state or not back.get("code"):
        raise NeedsLogin("unexpected answer from the SPS login (state mismatch or no code)")
    r = httpx.post(
        f"{AUTH_DOMAIN}/oauth/token",
        json={"grant_type": "authorization_code", "client_id": CLIENT_ID, "code_verifier": verifier,
              "code": back["code"], "redirect_uri": REDIRECT_URI},
        timeout=30,
    )
    if r.status_code != 200:
        raise NeedsLogin(f"code exchange failed: {r.status_code} {r.text[:200]}")
    return r.json()


# ---------------------------------------------------------------- organizations of one user
def _auth0_org(slug: str) -> Optional[str]:
    """Auth0 organization id (org_...) of a saved account, if known."""
    try:
        return json.loads(_org_file(slug).read_text())["auth0_org"]
    except Exception:
        t = load(slug)
        org = (t.claims().get("org_id") if t else None) or ""
        return org if org.startswith("org_") else None


def _identity_get(path: str, params: Optional[dict] = None) -> dict:
    t = get_token()
    r = httpx.get(f"{IDENTITY}{path}", params=params, timeout=30,
                  headers={"authorization": f"Bearer {t.access_token}", "accept": "application/json"})
    if r.status_code != 200:
        raise AccountError(f"identity API {path} answered {r.status_code}: {r.text[:200]}")
    return r.json()


def list_orgs() -> list[dict]:
    """Organizations the signed-in user (of the active account) belongs to."""
    ent = _identity_get("/v2/users/me", {"verbose_user": "true"}).get("acting_entity") or {}
    current = (ent.get("organization") or {}).get("id")
    saved = {a["org_id"]: a["account"] for a in list_accounts() if a["org_id"]}
    orgs = (ent.get("user_info") or {}).get("organizations") or []
    if not orgs and current:
        orgs = [{"id": current, "organization_name": (ent.get("organization") or {}).get("name")}]
    return [{
        "org_id": o.get("id"),
        "org_name": o.get("organization_name") or o.get("name"),
        "namespace": o.get("namespace"),
        "current": o.get("id") == current,
        "saved_account": saved.get(str(o.get("id"))) or saved.get(o.get("id")),
    } for o in orgs]


def _match_org(org: str, orgs: list[dict]) -> dict:
    key = org.strip().lower()
    hits = [o for o in orgs if key in (str(o["org_id"]).lower(), (o["org_name"] or "").lower(),
                                       (o["namespace"] or "").lower())]
    if not hits:
        hits = [o for o in orgs if key in (o["org_name"] or "").lower() or key in (o["namespace"] or "").lower()]
    if len(hits) != 1:
        names = [o["org_name"] for o in (hits or orgs)]
        raise AccountError(f"organization '{org}' matched {len(hits)} of this user's organizations: {names}")
    return hits[0]


def _auth0_org_of(org_id: str) -> str:
    # the detail route (/v2/organizations/<id>/) answers 403 for any organization but the current
    # one; the list route returns every organization of the user, external ids included
    found = _identity_get("/v2/organizations/", {"id": org_id}).get("results") or []
    for rec in found:
        if str(rec.get("id")) != str(org_id):
            continue
        for x in rec.get("external_ids") or []:
            if x.get("system") == "auth0" and x.get("external_id"):
                return x["external_id"]
    raise AccountError(f"organization {org_id} has no Auth0 id in its identity record")


def use_org(org: str, visible: bool = False, timeout_s: int = 60) -> Tokens:
    """Switch this process to another organization of the signed-in user. A saved account of that
    organization is reused; otherwise a token is obtained through `_authorize_capture` and saved as
    a new account. visible=False needs a live SSO session (raises NeedsLogin otherwise);
    visible=True shows the window so the user can sign in again or pass MFA."""
    source = active()
    target = _match_org(org, list_orgs())
    saved = target["saved_account"]
    if saved and not visible:
        if saved == source:
            return get_token()
        use_account(saved)
        try:
            return get_token()
        except NeedsLogin:
            use_account(source)  # its session expired: sign in to that organization again below
    auth0_org = (_auth0_org(saved) if saved else None) or _auth0_org_of(target["org_id"])
    pending = None
    if saved:
        profile = _profile_dir(saved)
    else:
        # a copy of the current browser profile carries the user's SSO cookie to the new account
        pending = profile = ACCOUNTS_DIR / f".pending-{os.getpid()}-{int(time.time())}"
        if _profile_dir(source).is_dir():
            shutil.copytree(_profile_dir(source), pending, symlinks=True, ignore_dangling_symlinks=True,
                            ignore=shutil.ignore_patterns("Singleton*", "Cache", "Code Cache", "GPUCache",
                                                          "GrShaderCache", "ShaderCache", "lockfile"))
    try:
        t = _tokens_from(_authorize_capture(profile, auth0_org, headless=not visible, timeout_s=timeout_s,
                                            creds=None if visible else _creds_for(source)))
        got = t.claims().get("http://sps/org-id")
        if got is not None and str(got) != str(target["org_id"]):
            raise NeedsLogin(f"SPS returned a token for organization {got}, not {target['org_id']}")
        slug = saved or _slug_for(t)
        if pending:
            (ACCOUNTS_DIR / slug).mkdir(parents=True, exist_ok=True)
            shutil.rmtree(_profile_dir(slug), ignore_errors=True)
            pending.replace(_profile_dir(slug))
            pending = None
    finally:
        if pending:
            shutil.rmtree(pending, ignore_errors=True)
    _save(t, slug)
    _org_file(slug).write_text(json.dumps({"auth0_org": auth0_org, "org_id": target["org_id"],
                                           "org_name": target["org_name"]}))
    use_account(slug)
    return t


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


def login(timeout_s: int = 300, add_account: bool = False, account: str = "",
          background: bool = True, window: bool = True) -> Tokens:
    """Login; the account becomes this process's active one. With SPS_EMAIL / SPS_PASSWORD
    configured (and background=True, and the account is that user's) it first signs in headlessly;
    the visible window is the fallback (window=False: raise NeedsLogin instead of opening it).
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
    global background_note
    background_note = ""
    creds = _creds_for(expected) if background else None
    try:
        captured = None
        if creds:
            org = _auth0_org(expected) if expected else None
            if expected:  # re-authenticating a saved account: pick its organization, not SPS_ORG
                name = next((x["org_name"] for x in list_accounts() if x["account"] == expected), None)
                creds = {**creds, "org": name or creds["org"]}
            try:
                if org:
                    captured = _authorize_capture(profile, org, headless=True, timeout_s=min(timeout_s, 90),
                                                  creds=creds)
                else:
                    captured = _browser_capture(profile, headless=True, timeout_s=min(timeout_s, 90), creds=creds)
            except NeedsLogin as e:
                background_note = str(e)
        if captured is None:
            if not window:
                raise NeedsLogin("background login failed: " + (background_note or "no SPS_EMAIL / SPS_PASSWORD set"))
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
    """Headless login of the active account, relying on the Auth0 SSO cookie in its profile and,
    when that session is gone, on the credentials from the environment if they are set."""
    slug = active()
    captured = None
    creds = _creds_for(slug)
    if creds:
        timeout_s = max(timeout_s, 90)
        name = next((x["org_name"] for x in list_accounts() if x["account"] == slug), None)
        creds = {**creds, "org": name or creds["org"]}
    org = _auth0_org(slug)
    if org:  # ask for this account's organization explicitly; the app would pick the last one used
        try:
            captured = _authorize_capture(_profile_dir(slug), org, headless=True, timeout_s=timeout_s, creds=creds)
        except NeedsLogin:
            if creds:
                raise  # rejected credentials or a second factor: the other route would hit the same wall
    if captured is None:
        captured = _browser_capture(_profile_dir(slug), headless=True, timeout_s=timeout_s, creds=creds)
    t = _tokens_from(captured, previous=load(slug))
    if _slug_for(t) != slug:
        raise NeedsLogin(f"browser session of '{slug}' now belongs to another organization")
    _save(t, slug)
    return t


def get_token(allow_browser: bool = True) -> Tokens:
    try:
        slug = active()
    except NeedsLogin:
        if allow_browser and _credentials():
            return login(timeout_s=90, window=False)  # nothing saved yet: sign in with the environment login
        raise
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
                "background_login": bool(_credentials()),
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
        "background_login": bool(_credentials()),
    }
