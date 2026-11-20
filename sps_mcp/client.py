"""Thin client for the SPS Commerce Testing & Certification (tnc-bridge) API."""
from __future__ import annotations

import base64
import time
from typing import Any, Optional
from urllib.parse import quote

import httpx

from . import auth

API = "https://api.spscommerce.com/tnc-bridge"
IDENTITY = "https://id.spsc.io/identity"
FM = "https://api.spscommerce.com/fulfillment-monitor"


class SpsError(Exception):
    pass


class SpsClient:
    def __init__(self):
        self._http = httpx.Client(timeout=60, headers={"accept": "application/json"})
        self._company_uid: Optional[int] = None
        self._setups_cache: tuple[float, list] | None = None

    # ---- transport -------------------------------------------------------
    def _request(self, method: str, url: str, params: dict | None = None,
                 json: Any = None, _retry: bool = True) -> Any:
        tok = auth.get_token()
        for attempt in range(4):
            r = self._http.request(method, url, params=params, json=json,
                                   headers={"authorization": f"Bearer {tok.access_token}"})
            if r.status_code != 429:
                break
            time.sleep(1.5 * (attempt + 1))  # fulfillment-monitor rate-limits bursts
        if r.status_code == 401 and _retry:
            # token rejected: force refresh/silent login once and retry
            try:
                auth.refresh(tok) if tok.refresh_token else auth.silent_login()
            except auth.NeedsLogin:
                auth.silent_login()
            return self._request(method, url, params, json, _retry=False)
        if r.status_code == 404:
            raise SpsError(f"not found: {url} -> {r.text[:200]}")
        if r.status_code >= 400:
            raise SpsError(f"HTTP {r.status_code} on {url}: {r.text[:300]}")
        return r.json()

    def _get(self, url: str, params: dict | None = None) -> Any:
        return self._request("GET", url, params=params)

    def _post(self, url: str, json: Any) -> Any:
        return self._request("POST", url, json=json)

    # ---- identity ----------------------------------------------------------
    def me(self) -> dict:
        return self._get(f"{IDENTITY}/v2/users/me", {"verbose_user": "true"})

    def company_uid(self) -> int:
        """Legacy numeric company id for the vendor (us), derived from the JWT org id."""
        if self._company_uid is None:
            org_id = auth.get_token().claims().get("http://sps/org-id")
            if not org_id:
                org_id = self.me()["acting_entity"]["organization"]["id"]
            self._company_uid = int(self._get(f"{API}/internal/company_id/{org_id}")["company_id"])
        return self._company_uid

    # ---- setups ------------------------------------------------------------
    def list_setups(self) -> list[dict]:
        if self._setups_cache and time.time() - self._setups_cache[0] < 60:
            return self._setups_cache[1]
        setups = self._get(f"{API}/setup/v2")["setups"]
        self._setups_cache = (time.time(), setups)
        return setups

    def get_setup(self, setup_uid: int) -> dict:
        return self._get(f"{API}/setup/v2/{setup_uid}")

    def find_setup(self, name_or_uid: str | int) -> dict:
        """Resolve a partner name fragment (case-insensitive) or numeric uid to a setup."""
        s = str(name_or_uid).strip()
        if s.isdigit():
            return self.get_setup(int(s))
        matches = [x for x in self.list_setups() if s.lower() in x["name"].lower()]
        if not matches:
            raise SpsError(f"no setup matches '{name_or_uid}'")
        if len(matches) > 1:
            # prefer the active one, else most recently added
            active = [m for m in matches if m["status"] != "complete"]
            matches = active or matches
            matches.sort(key=lambda m: m.get("date_added") or "", reverse=True)
        return matches[0]

    def alerts(self, setup_uid: int) -> list:
        return self._get(f"{API}/setup/{setup_uid}/alerts")["setup_alerts"]

    def details(self, setup_uid: int) -> dict:
        return self._get(f"{API}/setup/v5/{setup_uid}/details/")

    def document_details(self, setup_uid: int) -> dict:
        return self._get(f"{API}/setup/v2/{setup_uid}/document_details")

    def edi_setup_test(self, setup_uid: int) -> dict:
        return self._get(f"{API}/v2/companies/{self.company_uid()}/setups/{setup_uid}/edi-setup/test")

    def edi_info_test(self, setup_uid: int) -> dict:
        return self._get(f"{API}/v2/companies/{self.company_uid()}/setups/{setup_uid}/edi-info/test")

    def connection_test(self, setup_uid: int) -> dict:
        return self._get(f"{API}/v2/companies/{self.company_uid()}/setups/{setup_uid}/connection/test")

    def setup_direction(self, setup_uid: int) -> dict:
        return self._get(f"{API}/v2/companies/{self.company_uid()}/setups/{setup_uid}/setup-direction")

    # ---- specs -------------------------------------------------------------
    def list_specs(self, retailer_uid: int, setup_uid: int) -> list[dict]:
        return self._get(f"{API}/specs/{retailer_uid}/{setup_uid}")["specs"]

    def download_spec(self, retailer_uid: int, filename: str) -> bytes:
        d = self._get(f"{API}/specs/{retailer_uid}/{quote(filename)}")
        return base64.b64decode(d["payload"])

    # ---- testing -----------------------------------------------------------
    def scenarios(self, setup_uid: int) -> dict:
        return self._get(f"{API}/setup/v6/{setup_uid}/scenarios")

    def submit_scenarios(self, setup_uid: int, scenarios: list[dict]) -> dict:
        """Ask SPS to (re)dispatch inbound test documents to us. Each item:
        {omm_name, doctype, capability_uid} as found on the rows of scenarios().
        Returns {"exported": n}."""
        return self._post(f"{API}/setup/v4/{setup_uid}/scenarios/submit", {"scenarios": scenarios})

    def results(self, setup_uid: int, omm_name: str, doctype: str) -> list[dict]:
        return self._get(f"{API}/setup/v3/{setup_uid}/{quote(omm_name)}/document/{quote(doctype)}/results")["document_results"]

    def upload_shipping_label(self, setup_uid: int, scenario_row: dict, file_name: str, content: bytes) -> dict:
        """Upload a label file for a 'Shipping Label' scenario row (from scenarios()). The file
        travels base64-encoded inside the JSON body. SPS opens a support case for a consultant
        to review it and returns {"case_id": "<salesforce case id>"}."""
        vendor_uid = scenario_row.get("vendor_uid") or self.company_uid()
        return self._post(f"{API}/v2/companies/{vendor_uid}/setups/{setup_uid}/shipping-labels", {
            "file_name": file_name,
            "file_content": base64.b64encode(content).decode("ascii"),
            "omm_name": scenario_row["omm_name"],
            "tc_document_config_uid": scenario_row["tc_document_config_uid"],
            "datatype_uid": scenario_row["datatype_uid"],
            "service_uid": scenario_row["service_uid"],
            "company_uid": scenario_row["company_uid"],
            "vendor_uid": vendor_uid,
        })

    def parcel(self, parcel_uid: int) -> dict:
        d = self._get(f"{API}/parcel/{parcel_uid}")["parcel_details"]
        if d.get("parcel_uid") is None:
            raise SpsError(f"parcel {parcel_uid} not found (API returned empty parcel)")
        return d

    def error_parcels(self, setup_uid: int) -> list:
        return self._get(f"{API}/parcel/v2/{setup_uid}/errors")["error_parcels"]


    # ---- Fulfillment Monitor (production transaction history) ---------------
    # Stages whose payload is the X12 that crossed OUR connection, in probe order.
    EDI_STAGES = ("CommerceEDIfromService", "CommerceEDIOut", "EDIGatewayAPI", "CommerceEDIIn",
                  "CommerceEDItoService")
    APP_STAGES = ("FItoService", "NetSuiteConnectorFrom", "NetSuiteConnectorTo", "FIfromService")

    def fm_identity(self) -> dict:
        return self._get(f"{FM}/v1/userIdentity", {"addCompanyOverride": "true"})

    def fm_network(self) -> dict:
        """{docTypes, ediInfo (us), partners[] {company_id, name, org_id, orgIds, companyIds, edi_identifiers}}"""
        if not hasattr(self, "_fm_network"):
            self._fm_network = self._get(f"{FM}/networkConfig")
        return self._fm_network

    def fm_find_partner(self, name_or_id: str | int) -> dict:
        partners = self.fm_network()["partners"]
        key = str(name_or_id).strip()
        if key.isdigit():
            hits = [p for p in partners if str(p["company_id"]) == key or key in (p.get("companyIds") or [])]
        else:
            hits = [p for p in partners if p["name"].lower() == key.lower()]
            if not hits:
                hits = [p for p in partners if key.lower() in p["name"].lower()]
        if len(hits) != 1:
            names = sorted(p["name"] for p in (hits or partners))
            raise SpsError(f"partner '{name_or_id}' matched {len(hits)} partners: {names}")
        return hits[0]

    @staticmethod
    def fm_partner_clause(p: dict) -> str:
        orgs = p.get("orgIds") or [p["org_id"]]
        cids = p.get("companyIds") or [str(p["company_id"])]
        parts = [f"metadata.sender-org-id=={o}" for o in orgs] + [f"metadata.receiver-org-id=={o}" for o in orgs]
        parts += [f"metadata.DC4-sender-id=={c}" for c in cids] + [f"metadata.DC4-receiver-id=={c}" for c in cids]
        return "(" + ",".join(parts) + ")"

    def fm_search(self, q: str, page: int = 1, page_size: int = 25,
                  sort: str = "-metadata.date-received") -> dict:
        """RSQL search. ';' = AND, ',' = OR. Returns {results[], total_count, page_number, page_size}."""
        return self._post(f"{FM}/transactions/search", {
            "pageNumber": page, "pageSize": page_size, "sortField": sort, "_q": q, "isKeywordSearch": False})

    def fm_search_all(self, q: str, limit: int, page_size: int = 100) -> list[dict]:
        out, page = [], 1
        while len(out) < limit:
            d = self.fm_search(q, page=page, page_size=min(page_size, limit - len(out)))
            out.extend(d["results"])
            if len(d["results"]) < page_size or len(out) >= d["total_count"]:
                break
            page += 1
        return out[:limit]

    @staticmethod
    def fm_key(row: dict) -> str:
        return ":".join(row["fingerprints_identifier"])

    def fm_payload(self, key: str, parcel_id: str) -> Optional[str]:
        """Text of one parcel, or None if SPS does not retain that stage (404)."""
        try:
            return self._get(f"{FM}/transaction/{key}/payload/{parcel_id}").get("payload")
        except SpsError as e:
            if "not found" in str(e):
                return None
            raise

    def fm_html(self, key: str) -> str:
        tok = auth.get_token()
        r = self._http.get(f"{FM}/transaction/{key}/html", params={"excludeAckView": "true"},
                           headers={"authorization": f"Bearer {tok.access_token}"})
        if r.status_code >= 400:
            raise SpsError(f"HTTP {r.status_code} on html view: {r.text[:200]}")
        return r.text

    @staticmethod
    def parcel_id(p: dict) -> Optional[str]:
        """Payload id of a parcel entry: newer rows carry `id` ('prod_<n>'), older rows only the
        bare `parcel-id`, and the payload endpoint wants exactly the form the row carries."""
        return p.get("id") or p.get("parcel-id")

    def fm_edi(self, row: dict) -> tuple[Optional[str], Optional[str]]:
        """(x12_text, parcel_id) of the EDI file for a transaction row; probes retained stages."""
        key = self.fm_key(row)
        parcels = row["metadata"].get("parcels") or []
        for stage in self.EDI_STAGES:
            cands = [p for p in parcels if p.get("service-name") == stage and self.parcel_id(p)]
            for p in reversed(cands):  # the last parcel of a stage is the final file
                pid = self.parcel_id(p)
                txt = self.fm_payload(key, pid)
                if txt and txt.lstrip().startswith(("ISA", "UNA", "UNB")):
                    return txt, pid
        return None, None

    def fm_related(self, row: dict) -> list[dict]:
        """Other transactions sharing this one's fingerprint (parent/child docs)."""
        a, b = row["fingerprints_identifier"]
        return self.fm_search(f"fingerprints!={b};fingerprints=={a},parent_fingerprints=={a}", page_size=24)["results"]

    def fm_lifecycle(self, row: dict, partner_clause: str = "") -> list[dict]:
        """Transactions with the same business key (PO / invoice number) across the relationship."""
        k = row["metadata"].get("app-key-primary")
        if not k:
            return []
        q = f"(metadata.app-key-primary=={k},metadata.app-key-secondary=={k});(metadata.system-tag!=WebCopy);(metadata.redeliveries==false)"
        if partner_clause:
            q = partner_clause + ";" + q
        return self.fm_search(q, page_size=100)["results"]
