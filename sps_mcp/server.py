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
        "if not logged in call sps_login (opens a browser window for the user). Partners are 'setups'; "
        "identify them by name fragment (e.g. 'target') or numeric tc_setup_uid. "
        "Scenario failures live in sps_scenario_results / sps_parcel, not on the scenario list. "
        "Inbound test documents (850/860) are sent BY SPS to the vendor: use sps_send_test_docs to "
        "(re)dispatch them. Outbound documents (855/856/810) are sent through the vendor's own EDI "
        "connection, never through this server."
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
    """Turn auth/API errors into readable tool output instead of tracebacks."""
    @functools.wraps(fn)
    def wrapper(*a, **k):
        try:
            return fn(*a, **k)
        except auth.NeedsLogin as e:
            return f"NOT LOGGED IN ({e}). Call sps_login to open a browser window and sign in to SPS."
        except SpsError as e:
            return f"SPS API error: {e}"
    return wrapper


# ---------------------------------------------------------------- auth tools
@mcp.tool()
def sps_auth_status() -> str:
    """Show whether we hold a valid SPS token, for which org, and how long it is valid."""
    return _j(auth.status())


@mcp.tool()
def sps_login(timeout_seconds: int = 300) -> str:
    """Open a Chromium window on the user's screen showing the real SPS Commerce login page.
    Tell the user to sign in there (email, password, MFA); their credentials never pass through
    Claude. Blocks until the token is captured or the timeout elapses, then stores the tokens
    locally. Downloads Chromium on first use. Use only when sps_auth_status says not logged in."""
    try:
        t = auth.login(timeout_s=timeout_seconds)
    except Exception as e:
        return f"login failed: {e}"
    c = t.claims()
    return f"Logged in as org '{c.get('http://sps/org-name')}'. Token valid for {int(t.seconds_left)}s; refresh token stored: {bool(t.refresh_token)}."


@mcp.tool()
@_guard
def sps_whoami() -> str:
    """Identity of the logged-in user: name, org, company_uid and T&C permissions."""
    me = client().me()
    ent = me.get("acting_entity", {})
    return _j({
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
        return _j({"dry_run": True, "tc_setup_uid": uid, "would_send": selected})
    res = c.submit_scenarios(uid, payload)
    return _j({"tc_setup_uid": uid, "sent": res.get("exported"), "requested": len(payload),
               "documents": selected,
               "note": "SPS dispatches asynchronously; check dispatch_status with sps_list_scenarios "
                       "and the received X12 with sps_inbound_po."})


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


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
