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
        r = self._http.request(method, url, params=params, json=json,
                               headers={"authorization": f"Bearer {tok.access_token}"})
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
        return self._get(f"{API}/setup/v3/{setup_uid}/{quote(omm_name)}/document/{doctype}/results")["document_results"]

    def parcel(self, parcel_uid: int) -> dict:
        d = self._get(f"{API}/parcel/{parcel_uid}")["parcel_details"]
        if d.get("parcel_uid") is None:
            raise SpsError(f"parcel {parcel_uid} not found (API returned empty parcel)")
        return d

    def error_parcels(self, setup_uid: int) -> list:
        return self._get(f"{API}/parcel/v2/{setup_uid}/errors")["error_parcels"]
