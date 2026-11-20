# SPS Commerce Testing & Certification API — endpoint reference

Source: a browser HAR capture of the SPS Testing & Certification UI (226 entries) for one vendor
organisation testing against one retailer setup. All endpoints verified live with curl.

## Auth

- `Authorization: Bearer <auth0 JWT>` on every call. Chrome's HAR export stripped the header,
  but a live GET with the token returns 200 and without it returns 401.
- Token comes from Auth0 PKCE flow (`auth.spscommerce.com/authorize` → `POST /oauth/token`,
  client_id `XgViZevTMNFIioUlf8VyCWADisj1c6xN`, audience `https://spscommerce.com`,
  scope `openid profile email offline_access`, org `org_cr1ckLIaRSscYrZ8`). TTL is 1 hour
  (`iat`→`exp`). The token response includes a `refresh_token`, so a skill can refresh
  with `grant_type=refresh_token` instead of re-logging in.
- Only `Accept: application/json` is otherwise needed. Browser sends `x-request-id` (nanoid) — optional.
- Almost all tnc-bridge endpoints are **GET**. The writes captured so far are `POST .../scenarios/submit` (dispatch inbound test documents) and `POST .../shipping-labels` (label upload), see below.

## ID map (how the IDs chain)

| ID | Where it comes from | Example |
|---|---|---|
| identity org id (38 digits) | JWT claim `http://sps/org-id` or `/identity/v2/users/me` | <38-digit org id> |
| `company_uid` / "preprod_id" (vendor = us) | `GET /tnc-bridge/internal/company_id/{org_id}` | <vendor uid> |
| `tc_setup_uid` (one per retailer testing setup) | `GET /tnc-bridge/setup/v2` list | <setup uid> |
| retailer `company_uid` | setup detail `.company_uid` | <retailer uid> |
| `tc_document_config_uid` (one per doctype in setup) | scenarios list | one id per doctype (850/855/856/810/860) |
| `omm_name` (scenario name, used raw in URL path) | scenarios list | "Ship to DC - … - Option A - 1" |
| `parcel_uid` (one submitted/received document) | results list, `pass_result_uid` | <parcel uid> |
| `document_id` (test PO number) | scenarios / results | SPxxxxxxx |

## Endpoints — `https://api.spscommerce.com/tnc-bridge`

### Company / bootstrap
| Method | Path | Returns |
|---|---|---|
| GET | `/internal/company_id/{identity_org_id}` | `{company_id: <vendor uid>}` — maps identity org to legacy company_uid |
| GET | `/partnership/v1/company_names?company_uid={vendor_uid}` | `{company_uid, company_name}` |

### Setups (one per retailer you are testing with)
| Method | Path | Returns |
|---|---|---|
| GET | `/setup/v2` | `{user, setups:[…22], errors:[]}` — every testing setup for the vendor. Fields: tc_setup_uid, company_uid, name, status (`begin`/`action_needed`/…), document_count, document_complete_count, models_total/passed, scenarios_total/passed, documents_total/passed, workflow_status, sf_status, date_production_ready_deadline, date_certified, progresses[] |
| GET | `/setup/v2/{tc_setup_uid}` | Single setup, same shape, plus `progresses[]` = workflow phases (`phase_name`, `date_started`, `date_completed`) |
| GET | `/setup/{tc_setup_uid}/alerts` | `{user, setup_alerts:[]}` |
| GET | `/setup/v5/{tc_setup_uid}/details/` | Contact + vendor numbers (`vendor_1..10`), `vendor_number_validation`, `account_id` (Salesforce), `*_case_open` flags |
| GET | `/setup/{tc_setup_uid}/details/sf_contacts?account_id={sf_account_id}` | Salesforce contacts for the vendor account |
| GET | `/setup/v2/{tc_setup_uid}/document_details` | Retailer-required field values: `company_details.fields[]` (field_name, edi_location, usage, value, min/max_length, note, validation rules) and `item_details.items[].fields[]` (the test item data: SKU, qty, UOM…) |
| GET | `/v2/companies/{vendor_uid}/setups/{tc_setup_uid}/setup-direction` | `{is_one_directional: false}` |
| GET | `/v2/companies/{vendor_uid}/setups/{tc_setup_uid}/edi-info/test` | Retailer test ISA/GS: `{interchange_qualifier:"ZZ", interchange_id:"TST1<RETAILER>", group_id:"TST1<RETAILER>"}` |
| GET | `/v2/companies/{vendor_uid}/setups/{tc_setup_uid}/edi-setup/test` | Our test ISA/GS: `{test_edi_gs_id:"<our gs id>", test_edi_qualifier:"12:<our isa id>", test_vendor_number:"<vendor #>", submitted_date}` |
| GET | `/v2/companies/{vendor_uid}/setups/{tc_setup_uid}/connection/test` | Connection: `{connection_method_type:"AS2", as2_id:"<as2 id>", file_name, file_content(cert b64), url, port, algorithm, encryption_method}` |

### Specs
| Method | Path | Returns |
|---|---|---|
| GET | `/specs/{retailer_company_uid}/{tc_setup_uid}` | `{specs:[{name, filename, datatype}]}` — list of spec PDFs |
| GET | `/specs/{retailer_company_uid}/{filename}.pdf` | `{payload: "<base64 PDF>"}` — download a spec |

### Scenarios / test results (the core of testing)
| Method | Path | Returns |
|---|---|---|
| GET | `/setup/v6/{tc_setup_uid}/scenarios` | `{user, scenarios:[…48], unmatched, display_send_all, company_item_completeness}`. Each scenario: `omm_name`, `doctype` (850/855/856/810/860), `docname`, `status` (`PASS` / `IN PROCESS`), `result_count`, `pass_result_uid`, `pass_date`, `document_id` (PO#), `dispatch_status` (inbound docs only: `completed` / `doc_error`), `capability_uid` (needed for submit), `tc_document_config_uid`, `model_name`, `doc_flags` |
| POST | `/setup/v4/{tc_setup_uid}/scenarios/submit` | Body `{"scenarios":[{"omm_name","doctype":"850","capability_uid"}]}` (values copied from the scenario row). Asks SPS to (re)send those inbound test documents (850/860) to the vendor's EDI connection = the portal's "Send test data" / "Send All" button. Returns `{"exported": n}`. Outbound docs (855/856/810) are never submitted here; the vendor sends them over EDI. |
| POST | `/v2/companies/{vendor_uid}/setups/{tc_setup_uid}/shipping-labels` | Label upload for a `doctype:"Shipping Label"` scenario row. JSON body `{"file_name", "file_content":"<base64 of the file>", "omm_name", "tc_document_config_uid", "datatype_uid", "service_uid", "company_uid"(retailer), "vendor_uid"}`; everything except the file is copied from the scenario row. Returns **201** `{"case_id":"<salesforce case id>"}`: the label goes to an SPS consultant for review, it is not auto-validated. The attempt then appears in `.../document/Shipping%20Label/results` as `IN PROCESS` with `errors` holding the JSON string `{"filename", "notes"}`. |
| GET | `/setup/v3/{tc_setup_uid}/{omm_name url-encoded}/document/{doctype}/results` | `{document_results:[…], user}` — every attempt for that scenario+doctype, newest first. Each: `parcel_uid`, `status` (`PASS`/`FAIL`/`IN PROCESS`), `document_id`, `errors` (newline-joined string or null), `mailbag_mdn`, created/updated_date |
| GET | `/parcel/{parcel_uid}` | `{user, parcel_details:{doctype, doc_name, omm_name, status, errors:[{error-text, error-type}], data, edi_x12_text, updated_date, setup_scenario_count}}` — the raw X12 of what we sent (outbound) or what SPS sent us (inbound 850/860), plus structured errors |
| GET | `/parcel/v2/{tc_setup_uid}/errors` | `{error_parcels:[]}` — parcels in error across the setup |

## Supporting hosts (identity / misc)

| Method | URL | Purpose |
|---|---|---|
| GET | `https://id.spsc.io/identity/v2/users/me?verbose_user=true` | Who am I: user id, org, `permissions[]` (e.g. `tnc:*`) |
| GET | `https://id.spsc.io/identity/v2/organizations/{org_id}/` | Org record incl. `external_ids[]` (auth0, salesforce, webforms, businesscentral) |
| GET | `https://id.spsc.io/identity/users/me/subscriptions/` | Apps + roles the user is subscribed to |
| GET | `https://id.spsc.io/identity/v2/applications/?slug=tpe-workflow-guide&exposes_federated_module=true` | Federated-module lookup for the T&C UI (not needed) |
| GET | `https://id.spsc.io/identity/v1/user-hashes/hashes?keys=…` | Intercom user hash (not needed) |
| GET | `https://api.mna.spsapps.net/v1/events/user-web-events/unread/?target_user_id&target_user_org_id` | Notification badge count (not needed) |
| GET | `https://gateway.assortment.api.spscommerce.com/whoami` | Assortment app identity (not needed) |
| GET | `https://auth.spscommerce.com/authorize` / POST `/oauth/token` | Auth0 login + token exchange |

Everything else in the HAR is telemetry/CDN: launchdarkly, sentry, amplitude, intercom, google-analytics, web-assets.sps-cdn.com, cdn.*.spsc.io.

## Error / status semantics observed

- **HTTP 401** no/expired token. **HTTP 404** `{"detail":"Not found."}` for an unknown setup id.
- `GET /parcel/{bad_id}` returns **200** with every `parcel_details` field `null` — treat null `parcel_uid` as not found.
- Scenario `status`: `PASS` or `IN PROCESS` (never FAIL at scenario level; failures show in results/parcel).
- Result/parcel `status`: `PASS`, `FAIL`, `IN PROCESS`.
- `dispatch_status` on inbound (850/860) scenarios: `completed` = SPS has sent us the test doc; `doc_error` = SPS could not dispatch it (e.g. the prerequisite 855 has not passed yet).
- `errors` in results is one string with `\n` separators; `/parcel/{id}` gives the same as a list of `{error-text, error-type:"Validation Error"}`.
- Example 855 failure messages (business-rule validations, not syntax):
  - `For PO#: SPxxxxxxx, you must send ACK01 = IP for at least one item.`
  - `For PO#: SPxxxxxxx, you must send ACK01 = IA for two items.`
  - `Validation failed for field 'OrderQty' . The value that was sent '2.0' did not match what was expected. One of the following value(s) was expected: 1.0`
  - `PurchaseOrderNumber:SPxxxxxxx  if itemStatusCode is DR,IB THEN ItemScheduleQualifier is required and ItemScheduleDate is required`
  - `For scenario <omm_name>, an exception must be sent, the BAK02 provided was AD.`
