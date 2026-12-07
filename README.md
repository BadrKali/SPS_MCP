# sps-mcp — SPS Commerce Testing & Certification MCP server

## Instructions for Claude (installing this for a user)

If a user points you at this repository and asks to install or set up the SPS MCP:

1. Clone it somewhere permanent (not a temp dir), e.g. `~/tools/sps-mcp`, then run `./install.sh`
   from inside the clone (macOS, Linux, WSL, or Windows Git Bash). On Windows PowerShell follow the
   manual steps under *Setup* instead.
2. If the script reports missing Chromium libraries on Linux, ask the user to run the printed
   `sudo apt-get install ...` line themselves, then re-run `./install.sh`.
3. Confirm registration with `claude mcp get sps` (status should be Connected).
4. Tell the user to restart Claude Code (or run `/mcp`) so the `sps` tools load, then to say
   "log me in to SPS". That runs the `sps_login` tool: a browser window opens with the real SPS
   login page and the user signs in there. Never ask the user for their SPS password in chat.
5. Verify with the `sps_auth_status` and `sps_list_partners` tools.

Requirements: Python 3.11+, Claude Code (desktop or CLI), an SPS Commerce user account.

Lets Claude read SPS Commerce Testing & Certification (partners, workflow steps, test setup data,
EDI specs, scenarios, submission results and validation errors) without opening the SPS UI.
Endpoint reference: `SPS_ENDPOINTS.md`.

## Setup

```bash
git clone <repo-url> sps-mcp && cd sps-mcp
./install.sh          # venv, deps, Chromium, `claude mcp add --scope user sps`
```

Windows PowerShell (no Git Bash):
```powershell
python -m venv .venv
.venv\Scripts\pip install -e .
.venv\Scripts\playwright install chromium
claude mcp add --scope user sps -- "$PWD\.venv\Scripts\sps-mcp.exe"
```
Linux/WSL only, once: `sudo apt-get install -y libnspr4 libnss3 libasound2t64`.

Then in Claude Code say "log me in to SPS". Claude calls `sps_login`, a browser window opens with
the SPS login page, the user signs in (credentials never pass through Claude), and the token is stored.

## Authentication

SPS uses an Auth0 single-page-app client (PKCE only; device-code and password grants are disabled,
localhost redirects are rejected). So the server logs in through a real browser once:

1. `sps_login` tool (or `.venv/bin/python -m sps_mcp login`) opens Chromium on commerce.spscommerce.com.
2. You sign in. The server captures the `POST /oauth/token` response (access + refresh token).
3. Tokens are stored per account in `~/.config/sps-mcp/accounts/<org>/tokens.json` (mode 600). Each
   account has its own browser profile next to it (`browser-profile/`) so its Auth0 SSO session persists.
4. Every call then uses the cached token. Near expiry (1h) it refreshes with the refresh token;
   if that fails it retries a headless silent login via the saved profile; if that fails too the tool
   returns `NOT LOGGED IN` and asks for `sps_login`.

## Background login (no window)

Put the SPS login in `~/.config/sps-mcp/.env` and the server signs in by itself, in a headless
browser, whenever a new token is needed: first login, expired session, switching organization.

```
SPS_EMAIL=you@example.com
SPS_PASSWORD=your-password
# only if the account uses an authenticator app: its base32 setup key
SPS_TOTP_SECRET=
```

Run `chmod 600 ~/.config/sps-mcp/.env`. The same variables can instead be set in the `env` block of
the MCP server entry. `sps_auth_status` shows `background_login: true` when they are picked up.

- The password is stored in plain text on this machine; anyone who can read the file can sign in.
- A second factor sent by email, SMS or push cannot be answered in the background. The login then
  falls back to the window and says why.
- A rejected password is not retried, so a wrong value cannot lock the account.
- The environment login is only used for that user's own accounts. An account saved for another
  SPS user still signs in through the window.

## Multiple accounts

Several SPS accounts (one per organization) can stay logged in side by side, and every Claude
session works on its own active account, so two sessions can use two organizations at once.

- "Log me in to another SPS account" runs `sps_login(add_account=True)`: a fresh browser profile
  asks for credentials, and the account is saved next to the existing ones.
- "Use the <org> SPS account" runs `sps_use_account`: instant, no browser, this session only.
- A new session picks its account from, in order: the `SPS_ACCOUNT` environment variable, the account
  last used from the same working directory, or the only saved account. With several accounts and
  none of those it asks which one to use; it never guesses.
- `sps_logout` removes one account and leaves the others logged in.

### One user, several organizations

An SPS user is often linked to several organizations, and the login lands in only one of them.
After `sps_login` the result lists the user's organizations, and Claude asks which one to work in.

- "Which SPS orgs do I have?" runs `sps_orgs`.
- "Switch to the <org> org" runs `sps_use_org`: it requests a token for that organization using the
  browser session that is already signed in, so there is no second login. The organization is saved
  as its own account, and later switches are instant.
- If the browser session has expired, `sps_use_org(show_window=True)` opens the login window for
  that organization.

An older single-account install (`tokens.json` at the top of the config directory) is moved into
`accounts/` automatically on first use.

## Tools

| Tool | What it returns |
|---|---|
| `sps_auth_status` | This session's active account (org, token validity, seconds left) plus all saved accounts |
| `sps_accounts` | Saved accounts and which one this session uses |
| `sps_use_account` | Switch this session to another saved account, no login needed |
| `sps_orgs` | Organizations the signed-in user belongs to, and which one this session is in |
| `sps_use_org` | Switch this session to another organization of the same user, no second login |
| `sps_login` | Opens the browser login and stores tokens (`add_account=True` to add another SPS org, `account=` to re-authenticate a saved one) |
| `sps_logout` | Forgets one account's tokens and browser session (default: the active one) |
| `sps_whoami` | User / org / company_uid / T&C permissions |
| `sps_list_partners` | All retailer testing setups with status, progress, deadline |
| `sps_get_setup` | One setup: counts, dates, the 9 workflow steps, alerts |
| `sps_get_setup_details` | Step 2: contact, vendor #, our & retailer test ISA/GS, AS2 connection |
| `sps_get_test_data` | Step 4: required company fields and the test items |
| `sps_list_specs` / `sps_download_spec` | Retailer spec PDFs (download + text extraction) |
| `sps_list_scenarios` | Test plan grouped by scenario, filterable by doctype/status |
| `sps_scenario_results` | Every attempt for a scenario+doctype with error text |
| `sps_parcel` | One document: structured errors + raw X12 |
| `sps_failures` | Digest of latest attempt + errors for every non-passing document |
| `sps_inbound_po` | Raw X12 of the 850/860 SPS sent us, by PO number |
| `sps_send_test_docs` | Ask SPS to send / re-send inbound test 850s or 860s to our EDI connection (the portal's "Send test data") |
| `sps_upload_label` | Upload a shipping-label file (PDF) to a "Shipping Label" scenario document; opens an SPS consultant review case and returns its `case_id` (`dry_run=True` to preview) |
| `sps_history_partners` | Production trading-partner directory (live partners, ISA ids) from Fulfillment Monitor |
| `sps_history_search` | Search every real document SPS carried: by partner, doctype, status, PO/invoice number, date range |
| `sps_history_transaction` | Full detail of one historical transaction: routing, 997 status, stages, related docs, PO lifecycle |
| `sps_history_edi` | The raw X12 (or 997, ERP payload, HTML rendering) of a historical transaction, optionally saved to a file |
| `sps_history_download` | Bulk-download historical EDI files for a partner / doctype / date range into a folder with a manifest |

`partner` accepts a name fragment (`target`) or a numeric `tc_setup_uid`.

Two tools write to SPS: `sps_send_test_docs` (dispatch inbound test documents) and
`sps_upload_label` (shipping-label upload). Everything else is read-only; no endpoint has been
captured yet for acknowledging specs, saving setup details or editing item data. Record those UI
actions in a HAR to add them.

## Troubleshooting

- **`NOT LOGGED IN`** from any tool: run `sps_login` (or `.venv/bin/python -m sps_mcp login`).
- **`background login failed`**: the message names the step that stopped it (rejected email or password, a second factor). Fix `~/.config/sps-mcp/.env`, or sign in through the window.
- **Login window never appears** on Linux/WSL: Chromium libraries missing (see Setup) or no display.
- **Token keeps expiring**: SPS access tokens last 1 hour; refresh is automatic when a refresh token was
  captured (`sps_auth_status` shows `has_refresh_token`). If false, run `sps_login` again.
- **Wrong company**: tokens are per SPS user/org. If the same user belongs to the right organization, `sps_orgs` then `sps_use_org`. Otherwise check `sps_accounts`, then `sps_use_account` to switch or `sps_login(add_account=True)` to add the right one.
- **`ACCOUNT NOT SELECTED`**: several accounts are saved and this session has not picked one; use `sps_use_account`.
- **Update**: `git pull` in the clone; the editable install picks up changes on the next Claude Code start.
