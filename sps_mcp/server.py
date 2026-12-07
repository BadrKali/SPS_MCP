"""MCP server exposing SPS Commerce Testing & Certification to Claude."""
from __future__ import annotations

import functools
import json
import logging
from collections import OrderedDict
from pathlib import Path
from typing import Optional

from mcp.server.mcpserver import MCPServer

from . import auth
from .client import SpsClient, SpsError

logging.getLogger("httpx").setLevel(logging.WARNING)

mcp = MCPServer(
    "sps",
    instructions=(
        "Tools for SPS Commerce Testing & Certification (vendor side). Start with sps_auth_status; "
        "if not logged in call sps_login (opens a browser window for the user; when sps_auth_status "
        "shows background_login=true the login runs headlessly from SPS_EMAIL / SPS_PASSWORD and no "
        "window opens). Never ask the user to type their SPS password in the chat. Several SPS accounts "
        "(organizations) can be saved at once and each session works on its own active account: "
        "sps_accounts lists them, sps_use_account switches this session without a new login, and "
        "sps_login(add_account=True) adds another one. One SPS user is often linked to several "
        "organizations and the login lands in only one of them: sps_orgs lists the user's "
        "organizations and sps_use_org switches to another without signing in again. When "
        "sps_login reports several organizations, ask the user which one they want before doing "
        "anything else. Before any write, make sure the active "
        "account is the organization the user means. Partners are 'setups'; "
        "identify them by name fragment (e.g. 'target') or numeric tc_setup_uid. "
        "Scenario failures live in sps_scenario_results / sps_parcel, not on the scenario list. "
        "Inbound test documents (850/860) are sent BY SPS to the vendor: use sps_send_test_docs to "
        "(re)dispatch them. Outbound documents (855/856/810) are sent through the vendor's own EDI "
        "connection, never through this server. Shipping-label files are the exception: upload them "
        "with sps_upload_label (opens a case for SPS consultant review). Production history (every real document exchanged "
        "with live partners) lives in the sps_history_* tools: sps_history_partners -> "
        "sps_history_search -> sps_history_transaction / sps_history_edi / sps_history_download."
    ),
)
_client: Optional[SpsClient] = None


def client() -> SpsClient:
    global _client
    if _client is None:
        _client = SpsClient()
    return _client


def _j(obj) -> str:
    return json.dumps(obj, indent=1, default=str)


def _guard(fn):
    @functools.wraps(fn)
    def wrapper(*a, **k):
        try:
            return fn(*a, **k)
        except auth.AccountError as e:
            return f"ACCOUNT NOT SELECTED: {e}"
        except auth.NeedsLogin as e:
            return f"NOT LOGGED IN ({e}). Call sps_login so the user can sign in to SPS."
        except SpsError as e:
            return f"SPS API error: {e}"
        except Exception as e:  # keep the server alive; report the bug to the caller
            return f"tool error: {type(e).__name__}: {e}"
    return wrapper


# ---------------------------------------------------------------- auth tools
@mcp.tool()
def sps_auth_status() -> str:
    """This session's active SPS account (org, token validity, seconds left) plus every saved
    account. Each Claude session has its own active account."""
    try:
        return _j(auth.status())
    except Exception as e:
        return f"tool error: {type(e).__name__}: {e}"


@mcp.tool()
def sps_accounts() -> str:
    """List the saved SPS accounts (one per organization) and which one this session is using.
    Switch with sps_use_account; add another with sps_login(add_account=True)."""
    try:
        auth.active(required=False)
    except auth.AccountError:
        pass
    return _j(auth.list_accounts())


@mcp.tool()
def sps_use_account(account: str) -> str:
    """Make a saved SPS account the active one for THIS session only (other sessions keep theirs);
    no login needed. `account` is a name from sps_accounts or a unique fragment of the org name.
    The choice is also remembered as the default for sessions started in this working directory."""
    global _client
    try:
        slug = auth.use_account(account)
    except auth.AccountError as e:
        return f"ACCOUNT NOT SELECTED: {e}"
    _client = None  # drop cached company / partner data from the previous org
    return _j({"active_account": slug, "status": auth.status()})


def _orgs_note() -> str:
    """Sentence about the user's other organizations, empty when there is only one."""
    try:
        orgs = auth.list_orgs()
    except Exception as e:
        return f" (Could not list this user's organizations: {e})"
    if len(orgs) < 2:
        return ""
    names = [o["org_name"] + (" (current)" if o["current"] else "") for o in orgs]
    return (f" This user belongs to {len(orgs)} organizations: {names}. Ask the user which one to work "
            "in and switch with sps_use_org if it is not the current one.")


@mcp.tool()
def sps_orgs() -> str:
    """Organizations the signed-in SPS user belongs to: name, id, which one this session is in
    (`current`) and whether it is already saved as an account. Switch with sps_use_org."""
    try:
        return _j(auth.list_orgs())
    except auth.AccountError as e:
        return f"ACCOUNT NOT SELECTED: {e}"
    except auth.NeedsLogin as e:
        return f"NOT LOGGED IN: {e}. Call sps_login first."
    except Exception as e:
        return f"tool error: {type(e).__name__}: {e}"


@mcp.tool()
def sps_use_org(org: str, show_window: bool = False, timeout_seconds: int = 60) -> str:
    """Switch THIS session to another organization of the signed-in SPS user, without signing in
    again. `org` is a name from sps_orgs, a unique fragment of it, or the org id. The organization
    is saved as its own account, so later switches are instant (sps_use_account works too).
    Normally no window appears. If it answers that the browser session expired (login_required),
    call it again with show_window=True and a longer timeout_seconds (e.g. 300): a Chromium window
    opens for the user to sign in to that organization."""
    global _client
    try:
        t = auth.use_org(org, visible=show_window, timeout_s=timeout_seconds)
    except auth.AccountError as e:
        return f"ORGANIZATION NOT SELECTED: {e}"
    except auth.NeedsLogin as e:
        return (f"could not switch organization: {e}. If the browser session expired, retry with "
                "show_window=True so the user can sign in.")
    except Exception as e:
        return f"tool error: {type(e).__name__}: {e}"
    _client = None  # drop cached company / partner data from the previous org
    c = t.claims()
    return (f"Now working in org '{c.get('http://sps/org-name')}' (account '{auth.active()}', this session "
            f"only). Token valid for {int(t.seconds_left)}s; refresh token stored: {bool(t.refresh_token)}.")


@mcp.tool()
def sps_login(timeout_seconds: int = 300, add_account: bool = False, account: str = "") -> str:
    """Open a Chromium window on the user's screen showing the real SPS Commerce login page.
    Tell the user to sign in there (email, password, MFA); their credentials never pass through
    Claude. Blocks until the token is captured or the timeout elapses, then stores the tokens
    locally and makes that account active for this session. Downloads Chromium on first use.
    Default: re-authenticate this session's active account (use when a tool says NOT LOGGED IN).
    add_account=True: sign in to another SPS user / organization in a fresh browser profile; it is
    saved alongside the existing accounts, which stay logged in. account=<saved name>:
    re-authenticate that saved account instead of the active one. To merely switch between
    already-saved accounts use sps_use_account, which needs no browser. The login lands in one
    organization; when the user belongs to several, the result lists them: ask the user which one
    they want and switch with sps_use_org.
    Background login: when SPS_EMAIL and SPS_PASSWORD are configured (environment or
    ~/.config/sps-mcp/.env), the sign-in is done headlessly with them and no window opens; the
    window only appears as a fallback, and the result says why the background attempt failed.
    The environment login is only ever used for that user's own accounts; an account saved for
    another SPS user still signs in through the window."""
    global _client
    try:
        t = auth.login(timeout_s=timeout_seconds, add_account=add_account, account=account)
    except Exception as e:
        return f"login failed: {e}"
    _client = None  # drop cached company / partner data from the previous org
    c = t.claims()
    return (f"Logged in as org '{c.get('http://sps/org-name')}' (account '{auth.active()}', now active in this "
            f"session). Token valid for {int(t.seconds_left)}s; refresh token stored: {bool(t.refresh_token)}. "
            f"Saved accounts: {[a['account'] for a in auth.list_accounts()]}."
            + (f" Background login was tried first and failed ({auth.background_note}), so the window was used."
               if auth.background_note else "") + _orgs_note())


@mcp.tool()
def sps_logout(account: str = "") -> str:
    """Forget one saved SPS account: its tokens and browser session. Default is this session's
    active account; pass `account` to remove another. Other saved accounts are untouched."""
    global _client
    try:
        slug = auth.logout(account)
    except (auth.AccountError, auth.NeedsLogin) as e:
        return f"nothing removed: {e}"
    _client = None
    return f"logged out of '{slug}': tokens and browser session removed. Remaining: {[a['account'] for a in auth.list_accounts()]}"


@mcp.tool()
@_guard
def sps_whoami() -> str:
    """Identity of the logged-in user: name, org, company_uid and T&C permissions."""
    me = client().me()
    ent = me.get("acting_entity", {})
    return _j({
        "account": auth.active(),
        "audit": me.get("audit_string"),
        "org": ent.get("organization"),
        "company_uid": client().company_uid(),
        "tnc_permissions": [p for p in ent.get("permissions", []) if p.startswith("tnc")],
    })


# ---------------------------------------------------------------- partners / setups
@mcp.tool()
@_guard
def sps_list_partners(only_active: bool = False) -> str:
    """List trading-partner testing setups (retailers) for our company with status and progress.
    only_active=True hides setups whose status is 'complete'."""
    rows = []
    for s in client().list_setups():
        if only_active and s["status"] == "complete":
            continue
        rows.append({
            "tc_setup_uid": s["tc_setup_uid"], "name": s["name"], "status": s["status"],
            "workflow_status": s.get("workflow_status"),
            "scenarios": f"{s.get('scenarios_passed', 0)}/{s.get('scenarios_total', 0)}",
            "documents": f"{s.get('document_complete_count', 0)}/{s.get('document_count', 0)}",
            "deadline": s.get("date_production_ready_deadline"), "last_activity": s.get("date_last_activity"),
        })
    rows.sort(key=lambda r: (r["status"] == "complete", -(int(r["tc_setup_uid"]))))
    return _j(rows)


@mcp.tool()
@_guard
def sps_get_setup(partner: str) -> str:
    """Setup overview for a partner (name fragment or tc_setup_uid): status, counts, deadline and
    the 9 workflow steps with start/completion dates."""
    s = client().find_setup(partner)
    s = client().get_setup(s["tc_setup_uid"])
    steps = [
        {"step": i, "phase": p["phase_name"], "started": p.get("date_started"), "completed": p.get("date_completed")}
        for i, p in enumerate(s.get("progresses", []), 1)
    ]
    out = {k: s[k] for k in ("tc_setup_uid", "company_uid", "name", "status", "workflow_status", "sf_status",
                             "date_production_ready_deadline", "date_last_activity", "date_certified",
                             "scenarios_total", "scenarios_passed", "document_count", "document_complete_count")}
    out["steps"] = steps
    out["alerts"] = client().alerts(s["tc_setup_uid"])
    return _j(out)


@mcp.tool()
@_guard
def sps_get_setup_details(partner: str) -> str:
    """Step 2 'Test Setup Details': contact, vendor numbers, our test ISA/GS ids, the retailer's
    test ISA/GS ids, AS2/connection settings and open support-case flags."""
    c = client()
    uid = c.find_setup(partner)["tc_setup_uid"]
    d = c.details(uid)
    conn = c.connection_test(uid)
    conn.pop("file_content", None)  # certificate body is noise
    return _j({
        "tc_setup_uid": uid,
        "contact": {k: d.get(k) for k in ("first_name", "last_name", "email", "phone")},
        "vendor_numbers": [d[f"vendor_{i}"] for i in range(1, 11) if d.get(f"vendor_{i}")],
        "our_test_edi": c.edi_setup_test(uid),
        "retailer_test_edi": c.edi_info_test(uid),
        "connection": conn,
        "direction": c.setup_direction(uid),
        "open_cases": {k: d.get(k) for k in ("test_edi_case_open", "connection_method_case_open", "combined_case_open")},
        "salesforce_account_id": d.get("account_id"),
    })


@mcp.tool()
@_guard
def sps_get_test_data(partner: str) -> str:
    """Step 4 'Test Document Details': the company-level field values the retailer requires
    (with EDI location, usage and validation rules) and the test items (part numbers, qty, price)."""
    c = client()
    uid = c.find_setup(partner)["tc_setup_uid"]
    dd = c.document_details(uid)
    comp = dd["company_details"]
    fields = [{k: f.get(k) for k in ("field_name", "edi_location", "usage", "value", "min_length", "max_length", "note")}
              for f in comp["fields"]]
    items = []
    for it in dd["item_details"]["items"]:
        row = {"item_id": it["item_id"], "status": it["status"]}
        for f in it["fields"]:
            row[f["field_name"]] = f["value"]
        items.append(row)
    return _j({"tc_setup_uid": uid, "company_status": comp["status"],
               "isa_id_editable": comp.get("isa_id_editable"), "vendor_number_editable": comp.get("vendor_number_editable"),
               "company_fields": fields, "items": items,
               "conditional_validations": comp.get("conditional_validations")})


# ---------------------------------------------------------------- specs
@mcp.tool()
@_guard
def sps_list_specs(partner: str) -> str:
    """List the retailer's EDI specification PDFs (850/855/856/810/860 guidelines, testing process)."""
    c = client()
    s = c.find_setup(partner)
    return _j(c.list_specs(s["company_uid"], s["tc_setup_uid"]))


@mcp.tool()
@_guard
def sps_download_spec(partner: str, filename: str, out_dir: str = "specs", extract_text: bool = True) -> str:
    """Download one spec PDF (filename exactly as listed by sps_list_specs) into out_dir/<partner>/
    and, if extract_text, write a .txt next to it and return the extracted text (first 30k chars)."""
    c = client()
    s = c.find_setup(partner)
    pdf = c.download_spec(s["company_uid"], filename)
    folder = Path(out_dir) / s["name"].lower().replace(" ", "-").replace(",", "")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / filename
    path.write_bytes(pdf)
    if not extract_text:
        return f"saved {path} ({len(pdf)} bytes)"
    try:
        import pypdf
        text = "\n".join((p.extract_text() or "") for p in pypdf.PdfReader(str(path)).pages)
    except Exception as e:
        return f"saved {path} ({len(pdf)} bytes); text extraction failed: {e}"
    path.with_suffix(".txt").write_text(text)
    return f"saved {path} ({len(pdf)} bytes), text -> {path.with_suffix('.txt')}\n\n{text[:30000]}"


# ---------------------------------------------------------------- scenarios
@mcp.tool()
@_guard
def sps_list_scenarios(partner: str, doctype: str = "", status: str = "", only_pending: bool = False) -> str:
    """Testing scenarios for a partner, grouped by scenario name. Each row: doctype, status
    (PASS / IN PROCESS), PO number, attempts, dispatch_status for inbound docs
    ('doc_error' = SPS cannot send it yet because a prerequisite document has not passed).
    Filters: doctype='855', status='PASS'|'IN PROCESS', only_pending=True (= not PASS)."""
    c = client()
    uid = c.find_setup(partner)["tc_setup_uid"]
    d = c.scenarios(uid)
    groups: "OrderedDict[str, list]" = OrderedDict()
    for s in d["scenarios"]:
        if doctype and s["doctype"] != doctype:
            continue
        if status and s["status"].upper() != status.upper():
            continue
        if only_pending and s["status"] == "PASS":
            continue
        groups.setdefault(s["omm_name"], []).append({
            "doctype": s["doctype"], "docname": s["docname"], "status": s["status"],
            "po": s.get("document_id"), "attempts": s.get("result_count"),
            "dispatch_status": s.get("dispatch_status"), "model": s.get("model_name"),
        })
    summary = {"tc_setup_uid": uid, "rows": sum(len(v) for v in groups.values()),
               "unmatched_documents": d.get("unmatched"),
               "scenarios": [{"scenario": k, "documents": v} for k, v in groups.items()]}
    return _j(summary)


@mcp.tool()
@_guard
def sps_scenario_results(partner: str, scenario: str, doctype: str) -> str:
    """All submission attempts for one scenario + doctype (newest first) with status, PO,
    parcel_uid and the validation error text. `scenario` is the exact omm_name from
    sps_list_scenarios (a unique fragment is accepted)."""
    c = client()
    uid = c.find_setup(partner)["tc_setup_uid"]
    names = {s["omm_name"] for s in c.scenarios(uid)["scenarios"] if s["doctype"] == doctype}
    exact = scenario if scenario in names else None
    if not exact:
        cands = [n for n in names if scenario.lower() in n.lower()]
        if len(cands) != 1:
            return f"scenario fragment matched {len(cands)} names for doctype {doctype}: {sorted(cands) or sorted(names)}"
        exact = cands[0]
    rows = c.results(uid, exact, doctype)
    return _j({"scenario": exact, "doctype": doctype, "attempts": [
        {k: r.get(k) for k in ("parcel_uid", "status", "document_id", "created_date", "updated_date", "errors")}
        for r in rows]})


INBOUND_DOCTYPES = ("850", "860")


@mcp.tool()
@_guard
def sps_send_test_docs(partner: str, scenario: str = "", doctype: str = "850",
                       all_scenarios: bool = False, dry_run: bool = False) -> str:
    """Ask SPS to send (or re-send) inbound test documents (850 / 860) to our EDI connection.
    This is the 'Send test data' action of the T&C portal. Select one scenario with a unique
    omm_name fragment, or all_scenarios=True to send every scenario of that doctype
    (like the portal's 'Send All'). dry_run=True only shows what would be sent.
    Outbound documents (855/856/810) cannot be sent here; they go through the vendor's EDI channel."""
    if doctype not in INBOUND_DOCTYPES:
        return (f"doctype {doctype} is outbound (sent by us to SPS through our EDI connection); "
                f"only {', '.join(INBOUND_DOCTYPES)} can be dispatched by SPS.")
    if not scenario and not all_scenarios:
        return "give a scenario name fragment, or all_scenarios=True"
    c = client()
    uid = c.find_setup(partner)["tc_setup_uid"]
    rows = [s for s in c.scenarios(uid)["scenarios"] if s["doctype"] == doctype]
    if not all_scenarios:
        exact = [s for s in rows if s["omm_name"] == scenario]
        cands = exact or [s for s in rows if scenario.lower() in s["omm_name"].lower()]
        if len(cands) != 1:
            return (f"scenario fragment matched {len(cands)} {doctype} scenarios: "
                    f"{sorted(s['omm_name'] for s in (cands or rows))}")
        rows = cands
    payload = [{"omm_name": s["omm_name"], "doctype": s["doctype"], "capability_uid": s["capability_uid"]}
               for s in rows]
    selected = [{"scenario": s["omm_name"], "doctype": s["doctype"], "status": s["status"],
                 "previous_dispatch_status": s.get("dispatch_status"), "po": s.get("document_id")}
                for s in rows]
    if dry_run:
        return _j({"dry_run": True, "account": auth.active(), "tc_setup_uid": uid, "would_send": selected})
    res = c.submit_scenarios(uid, payload)
    return _j({"account": auth.active(), "tc_setup_uid": uid, "sent": res.get("exported"), "requested": len(payload),
               "documents": selected,
               "note": "SPS dispatches asynchronously; check dispatch_status with sps_list_scenarios "
                       "and the received X12 with sps_inbound_po."})


LABEL_DOCTYPE = "Shipping Label"
LABEL_MAX_BYTES = 10 * 1024 * 1024


@mcp.tool()
@_guard
def sps_upload_label(partner: str, file_path: str, scenario: str = "", dry_run: bool = False) -> str:
    """Upload a shipping-label file (normally a PDF of the GS1-128 / UCC-128 label) to a
    'Shipping Label' scenario document, like the portal's label upload. `scenario` is a unique
    omm_name fragment; it may be omitted when the setup has a single Shipping Label scenario.
    Each upload opens a support case for an SPS consultant to review the label, so it is not
    validated instantly: the attempt shows as IN PROCESS in sps_scenario_results
    (doctype='Shipping Label'). dry_run=True shows what would be uploaded without sending."""
    c = client()
    uid = c.find_setup(partner)["tc_setup_uid"]
    rows = [s for s in c.scenarios(uid)["scenarios"] if s["doctype"] == LABEL_DOCTYPE]
    if not rows:
        return f"setup {uid} has no '{LABEL_DOCTYPE}' scenario documents"
    exact = [s for s in rows if s["omm_name"] == scenario]
    cands = exact or [s for s in rows if scenario.lower() in s["omm_name"].lower()]
    if len(cands) != 1:
        return (f"scenario fragment matched {len(cands)} {LABEL_DOCTYPE} scenarios: "
                f"{sorted(s['omm_name'] for s in (cands or rows))}")
    row = cands[0]
    path = Path(file_path).expanduser()
    if not path.is_file():
        return f"file not found: {path}"
    content = path.read_bytes()
    if not content:
        return f"file is empty: {path}"
    if len(content) > LABEL_MAX_BYTES:
        return f"file is {len(content)} bytes; refusing to upload more than {LABEL_MAX_BYTES} bytes as a label"
    info = {"account": auth.active(), "tc_setup_uid": uid, "retailer": row.get("company_name"), "scenario": row["omm_name"],
            "scenario_status": row["status"], "previous_attempts": row.get("result_count"),
            "file": str(path), "file_name": path.name, "bytes": len(content)}
    if dry_run:
        return _j({"dry_run": True, "would_upload": info})
    res = c.upload_shipping_label(uid, row, path.name, content)
    latest = None
    try:
        attempts = c.results(uid, row["omm_name"], LABEL_DOCTYPE)
        latest = {k: attempts[0].get(k) for k in ("parcel_uid", "status", "created_date", "errors")} if attempts else None
    except SpsError as e:
        latest = f"uploaded, but reading the results back failed: {e}"
    return _j({"uploaded": info, "case_id": res.get("case_id"), "latest_attempt": latest,
               "note": "An SPS consultant reviews the label under this case; check progress with "
                       "sps_scenario_results (doctype='Shipping Label')."})


@mcp.tool()
@_guard
def sps_parcel(parcel_uid: int, include_edi: bool = True) -> str:
    """One submitted/received document: doctype, scenario, status, structured validation errors
    and (optionally) the raw X12 text. Works for outbound docs we sent and inbound test POs."""
    p = client().parcel(parcel_uid)
    out = {k: p.get(k) for k in ("parcel_uid", "doctype", "doc_name", "omm_name", "status", "updated_date", "company_name")}
    out["errors"] = [e.get("error-text") for e in p.get("errors") or []]
    if include_edi:
        out["edi_x12"] = p.get("edi_x12_text") or p.get("data")
    return _j(out)


@mcp.tool()
@_guard
def sps_failures(partner: str) -> str:
    """One-shot error digest: for every non-PASS scenario document that has attempts, fetch the
    latest attempt and report its status and error messages. Also lists setup-level error parcels."""
    c = client()
    uid = c.find_setup(partner)["tc_setup_uid"]
    out = []
    for s in c.scenarios(uid)["scenarios"]:
        if s["status"] == "PASS" or not s.get("result_count"):
            continue
        try:
            rows = c.results(uid, s["omm_name"], s["doctype"])
        except SpsError as e:
            out.append({"scenario": s["omm_name"], "doctype": s["doctype"], "error": str(e)})
            continue
        if not rows:
            continue
        latest = rows[0]
        out.append({"scenario": s["omm_name"], "doctype": s["doctype"], "po": latest.get("document_id"),
                    "parcel_uid": latest.get("parcel_uid"), "status": latest.get("status"),
                    "updated": latest.get("updated_date"),
                    "errors": (latest.get("errors") or "").split("\n") if latest.get("errors") else [],
                    "dispatch_status": s.get("dispatch_status")})
    return _j({"tc_setup_uid": uid, "documents_with_attempts": out, "error_parcels": c.error_parcels(uid)})


@mcp.tool()
@_guard
def sps_inbound_po(partner: str, po_number: str) -> str:
    """Raw X12 of an inbound test document (850/860) SPS sent us, looked up by PO number.
    Useful to build the matching 855/856/810."""
    c = client()
    uid = c.find_setup(partner)["tc_setup_uid"]
    hits = []
    for s in c.scenarios(uid)["scenarios"]:
        if s.get("document_id") == po_number and s["doctype"] in ("850", "860") and s.get("result_count"):
            rows = c.results(uid, s["omm_name"], s["doctype"])
            if not rows:
                continue
            best = next((r for r in rows if r.get("status") == "PASS"), rows[0])
            p = c.parcel(best["parcel_uid"])
            hits.append({"scenario": s["omm_name"], "doctype": s["doctype"], "parcel_uid": best["parcel_uid"],
                         "status": best.get("status"), "edi_x12": p.get("edi_x12_text") or p.get("data")})
    return _j(hits) if hits else f"no received 850/860 with PO {po_number}"


# =============================================================================
# Fulfillment Monitor: production transaction history ("historical files")
# =============================================================================
_FM_BASE_FILTER = "(metadata.system-tag!=WebCopy);(metadata.redeliveries==false)"


def _fm_row(c: SpsClient, x: dict) -> dict:
    md = x["metadata"]
    err_steps = sorted({st for st in (md.get("statuses") or [])
                        if any(m in st for m in ("WithErrors", "Errored", "Fail", "Reject")) and "NoErrors" not in st})
    return {
        "key": c.fm_key(x),
        "doctype": md.get("doc-type"), "status": md.get("status"),
        "sender": md.get("sender-name"), "receiver": md.get("receiver-name"),
        "received": md.get("date-received"), "sent": md.get("date-sent"),
        "business_key": md.get("app-key-primary"), "business_key_name": md.get("app-key-primary-name"),
        "po": (md.get("app-keys") or {}).get("PurchaseOrderNumber"),
        "invoice": (md.get("app-keys") or {}).get("InvoiceNumber"),
        "ship_to": (md.get("app-keys") or {}).get("ShipToLocationNumber") or (md.get("app-keys") or {}).get("ShipToLocation"),
        "source_filename": md.get("source-filename"), "destination_filename": md.get("destination-filename"),
        "ack_status": md.get("ack-to-status"),
        "system_tag": md.get("system-tag"),  # 'DoNotRoute' = SPS kept it but sent nothing; 'WebCopy' = web-form copy
        "error_steps": err_steps or None,
    }


def _fm_query(c: SpsClient, partner: str, doctype: str, status: str, business_key: str,
              date_from: str, date_to: str, include_web_copies: bool) -> tuple[str, Optional[dict]]:
    parts, p = [], None
    if partner:
        p = c.fm_find_partner(partner)
        parts.append(c.fm_partner_clause(p))
    if doctype:
        parts.append("(" + ",".join(f"metadata.doc-type=={d.strip()}" for d in doctype.split(",")) + ")")
    if status:
        parts.append(f"(metadata.status=={status.strip().title()})")
    if business_key:
        parts.append(f"(metadata.app-key-primary=={business_key},metadata.app-key-secondary=={business_key})")
    if date_from:
        parts.append(f"(metadata.date-received=ge={date_from if 'T' in date_from else date_from + 'T00:00:00Z'})")
    if date_to:
        parts.append(f"(metadata.date-received=le={date_to if 'T' in date_to else date_to + 'T23:59:59Z'})")
    if not include_web_copies:
        parts.append(_FM_BASE_FILTER)
    return ";".join(parts) or "(metadata.redeliveries==false)", p


@mcp.tool()
@_guard
def sps_history_partners() -> str:
    """Production trading-partner directory from SPS Fulfillment Monitor (live partners, not test
    setups): name, SPS company id, ISA ids. Also returns our own EDI identifiers and the doc types
    we exchange. Use the name (or company id) as `partner` in the other sps_history_* tools."""
    c = client()
    n = c.fm_network()
    us = n.get("ediInfo") or {}
    ids = lambda p: sorted({f"{i['interchange_qualifier']}:{i['interchange_id']}" for i in (p.get("edi_identifiers") or [])})
    return _j({
        "us": {"name": us.get("name"), "company_id": us.get("company_id"), "isa_ids": ids(us)},
        "doctypes": n.get("docTypes"),
        "partners": [{"name": p["name"], "company_id": p["company_id"], "isa_ids": ids(p)}
                     for p in sorted(n["partners"], key=lambda p: p["name"].lower())],
    })


@mcp.tool()
@_guard
def sps_history_search(partner: str = "", doctype: str = "", status: str = "", business_key: str = "",
                       date_from: str = "", date_to: str = "", page: int = 1, page_size: int = 25,
                       include_web_copies: bool = False) -> str:
    """Search the production transaction history (every real document SPS carried for us).
    Filters, all optional: partner (name fragment or company id from sps_history_partners),
    doctype ('850' or '850,860'), status ('Complete' | 'Error'), business_key (PO or invoice number),
    date_from / date_to (YYYY-MM-DD, on SPS received date). Newest first, paged.
    Each row has a `key` for sps_history_transaction / sps_history_edi."""
    c = client()
    q, p = _fm_query(c, partner, doctype, status, business_key, date_from, date_to, include_web_copies)
    d = c.fm_search(q, page=page, page_size=min(page_size, 100))
    return _j({"total": d["total_count"], "page": d["page_number"], "page_size": d["page_size"],
               "partner": p["name"] if p else None, "query": q,
               "rows": [_fm_row(c, x) for x in d["results"]]})


@mcp.tool()
@_guard
def sps_history_transaction(key: str, include_related: bool = True) -> str:
    """Full detail of one historical transaction: metadata, routing (from/to service, ISA ids,
    filenames, 997 status), the processing stages (parcels) and, optionally, the related documents
    (same fingerprint) and the lifecycle (same PO / invoice number across the relationship).
    `key` comes from sps_history_search."""
    c = client()
    a, b = key.split(":", 1)
    d = c.fm_search(f"fingerprints_identifier=={a};fingerprints_identifier=={b}", page_size=5)
    if not d["results"]:
        return f"no transaction with key {key}"
    x = d["results"][0]
    md = x["metadata"]
    out = _fm_row(c, x)
    out.update({
        "datatype": md.get("datatype"), "from_service": md.get("from-service"), "to_service": md.get("to-service"),
        "source_isa": f"{md.get('source-sender-isa-id')} -> {md.get('source-receiver-isa-id')}",
        "destination_isa": f"{md.get('destination-sender-isa-id')} -> {md.get('destination-receiver-isa-id')}",
        "as2_message_id": md.get("source-as2-message-id"),
        "ack_parcel_id": md.get("ack-from-parcel-id"),
        "error_parcel_ids": md.get("error-parcel-ids"),
        "app_keys": md.get("app-keys"),
        "statuses": md.get("statuses"),
        "stages": [{"parcel_id": c.parcel_id(p), "service": p.get("service-name"), "data_key": p.get("service-data-key")}
                   for p in (md.get("parcels") or [])],
    })
    if include_related:
        out["related"] = [_fm_row(c, r) for r in c.fm_related(x)]
        out["lifecycle"] = [_fm_row(c, r) for r in c.fm_lifecycle(x)]
    return _j(out)


@mcp.tool()
@_guard
def sps_history_edi(key: str, save_to: str = "", which: str = "edi") -> str:
    """The actual file of a historical transaction. which='edi' (default) returns the raw X12 that
    crossed our connection (SPS keeps only a few stages; the tool probes them). which='ack' returns
    the 997. which='app' returns the ERP-side payload when SPS integrates the ERP (e.g. NetSuite XML).
    which='html' returns SPS's human-readable rendering. which='<parcel_id>' returns that stage.
    save_to: optional file path to write the content to (returned content is then truncated)."""
    c = client()
    a, b = key.split(":", 1)
    d = c.fm_search(f"fingerprints_identifier=={a};fingerprints_identifier=={b}", page_size=5)
    if not d["results"]:
        return f"no transaction with key {key}"
    x = d["results"][0]
    md = x["metadata"]
    parcel = None
    if which == "edi":
        text, parcel = c.fm_edi(x)
    elif which == "ack":
        parcel = md.get("ack-from-parcel-id")
        text = c.fm_payload(key, parcel) if parcel else None
    elif which == "app":
        text = None
        for stage in c.APP_STAGES:
            for p in reversed([p for p in (md.get("parcels") or []) if p.get("service-name") == stage and c.parcel_id(p)]):
                text = c.fm_payload(key, c.parcel_id(p))
                if text:
                    parcel = c.parcel_id(p)
                    break
            if text:
                break
    elif which == "html":
        text = c.fm_html(key)
    else:
        parcel = which
        text = c.fm_payload(key, which)
    if not text:
        hint = " (system-tag DoNotRoute: SPS stored this document but did not send it anywhere)" if md.get("system-tag") == "DoNotRoute" else ""
        return f"SPS does not retain a '{which}' payload for {key} (doctype {md.get('doc-type')}, status {md.get('status')}){hint}"
    if save_to:
        path = Path(save_to).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return _j({"saved": str(path), "bytes": len(text), "parcel_id": parcel, "preview": text[:400]})
    return _j({"parcel_id": parcel, "doctype": md.get("doc-type"), "content": text})


def _safe(s: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in str(s or ""))[:60]


@mcp.tool()
@_guard
def sps_history_download(partner: str = "", doctype: str = "", status: str = "", business_key: str = "",
                         date_from: str = "", date_to: str = "", limit: int = 100,
                         out_dir: str = "sps_history") -> str:
    """Bulk-download historical EDI files to disk. Same filters as sps_history_search; fetches up
    to `limit` newest transactions and writes each raw X12 as
    <out_dir>/<partner>/<received date>_<doctype>_<business key>_<parcel>.edi plus manifest.json.
    Rows whose EDI SPS no longer retains are listed under `skipped`. Expect ~1 s per file."""
    c = client()
    q, p = _fm_query(c, partner, doctype, status, business_key, date_from, date_to, False)
    rows = c.fm_search_all(q, limit=max(1, min(limit, 1000)))
    folder = Path(out_dir).expanduser() / _safe(p["name"] if p else "all-partners")
    folder.mkdir(parents=True, exist_ok=True)
    written, skipped = [], []
    for x in rows:
        md = x["metadata"]
        text, parcel = c.fm_edi(x)
        row = _fm_row(c, x)
        if not text:
            skipped.append(row)
            continue
        name = f"{(md.get('date-received') or '')[:10]}_{md.get('doc-type')}_{_safe(md.get('app-key-primary') or 'nokey')}_{parcel}.edi"
        (folder / name).write_text(text)
        row["file"] = str(folder / name)
        written.append(row)
    (folder / "manifest.json").write_text(json.dumps({"query": q, "files": written, "skipped": skipped}, indent=1, default=str))
    return _j({"folder": str(folder), "matched": len(rows), "written": len(written), "skipped": len(skipped),
               "files": [w["file"] for w in written][:50], "skipped_rows": skipped[:20]})


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
