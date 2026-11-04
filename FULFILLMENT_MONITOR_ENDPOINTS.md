# SPS Commerce Fulfillment Monitor API (production transaction history)

Captured 2026-11-03 from a HAR of `commerce.spscommerce.com/fulfillment-monitor/` while browsing a
live (post-certification) trading partner. Base URL: `https://api.spscommerce.com/fulfillment-monitor`.
This is a different app from Testing & Certification (`/tnc-bridge`, see SPS_ENDPOINTS.md).

## Auth
- Same Auth0 tenant, audience `https://spscommerce.com`, scope `openid profile email offline_access`,
  1 h access token + refresh token.
- The Fulfillment Monitor SPA runs its **own** silent authorize with a different client:
  `client_id=CzL9QPAB5NcqrCOpys0TUPuJkAIndrz6`, `redirect_uri=.../fulfillment-monitor/oauth/callback`,
  `organization=org_…`, `prompt=none`. The commerce shell uses `XgViZevTMNFIioUlf8VyCWADisj1c6xN`.
  Verified 2026-11-03: the shell token (client `XgViZ…`, the one the MCP stores) **is accepted** by
  `/fulfillment-monitor/*`, so no second token is needed.
- All calls are plain `Authorization: Bearer <token>`, no org header.

## Bootstrap (GET)
| Path | Returns |
|---|---|
| `/v1/userIdentity?addCompanyOverride=true` | identity (user, roles e.g. `fulmon:external`, organization {id, organization_name}), `userType`, LaunchDarkly flags |
| `/v1/userSettings` | identity + UI settings |
| `/networkConfig` | `docTypes[]`, `ediInfo` (our `company_id` = DC4 company id, our `edi_identifiers[]` {interchange_qualifier, interchange_id, group_id}, name, org_id), **`partners[]`** = trading partner directory: `{company_id, name, org_id, orgIds[], companyIds[], edi_identifiers[]}` |
| `/networkConfig/rawResults` | same, plus per-doctype `{receiver: SUPPORTED/UNSUPPORTED/DISABLED, sender: …}` capability matrix |
| `/v2/savedSearch/document/getAll?addCompanyOverride=true` | saved searches / scheduled reports (shows the advancedSearchForm field names) |
| `/v1/storage/documentSearch/preset/userSettings?ifNotFound200=true` | grid preset: enabled columns, page size, sort |
| `/v1/taskQueue` | `{executions[], redeliveryJobs[]}` (export + redelivery jobs) |
| `/feature-settings/org/autoResolve?ifNotFound200=true` | org feature flag |

## Transaction search (POST `/transactions/search`)
Body:
```json
{"pageNumber":1,"pageSize":100,"sortField":"-metadata.date-received","_q":"<RSQL>","isKeywordSearch":false}
```
`_q` is RSQL/FIQL: `;` = AND, `,` = OR, `==`, `!=`, `=gt=`; parentheses group.
Filter building blocks seen:
- Partner: `(metadata.sender-org-id==<org>,metadata.receiver-org-id==<org>,metadata.DC4-sender-id==<company_id>,metadata.DC4-receiver-id==<company_id>)` — org_id + company_id come from `networkConfig.partners[]`.
- Doc type: `(metadata.doc-type==850)`
- Hide web-form copies: `(metadata.system-tag!=WebCopy)`; hide redeliveries: `(metadata.redeliveries==false)`
- By business key: `(metadata.app-key-primary==<PO#>,metadata.app-key-secondary==<PO#>)` plus `last_ts=gt=<iso>` (the PO "lifecycle" view, pageSize 300)
- Exact transaction: `fingerprints_identifier==<a>;fingerprints_identifier==<b>`
- Related/child docs of a transaction: `fingerprints!=<b>;fingerprints==<a>,parent_fingerprints==<a>`

Response: `{results[], total_count, page_number, page_size, took}`. Each result:
`{id, fingerprints[], fingerprints_identifier[2], parent_fingerprints[], metadata{…}}`.
**Transaction key** used in detail URLs = `fingerprints_identifier[0] + ":" + fingerprints_identifier[1]`.

Useful `metadata` fields:
- `doc-type`, `datatype` (e.g. "NetSuite Add Response"), `status` (`Complete` / `Error`), `statuses[]` (per-service step log, e.g. `AS2_S`, `CVAN_Y`, `FIfromService_CompletedWithErrors`), `error-parcel-ids[]` (null when clean)
- `sender-name`, `receiver-name`, `sender-org-id[]`, `receiver-org-id[]`, `DC4-sender-id`, `DC4-receiver-id`, `relationship-uid`
- `date-received`, `date-sent`, `processing-time`, `redeliveries`, `system-tag` (`WebCopy`, `DoNotRoute`), `customer-visible`, `environments[]`
- `app-key-primary` / `app-key-primary-name` (PO number or Invoice number), `app-keys{}` (PurchaseOrderNumber, InvoiceNumber, ShipToLocation…, TradingPartnerID, DeliveryRequested)
- `source-filename`, `source-sender-isa-id`, `source-receiver-isa-id`, `destination-*-isa-id`, `source-as2-message-id`, `sender-mailbox-id`
- `ack-to-status` (`A` = 997 accepted), `ack-from-parcel-id` (parcel id of the 997 we sent)
- `from-service` / `to-service`, `source-data-class` (`EDI`/`APP`), `destination-data-class`
- `parcels[]`: every processing stage `{id:"prod_<n>", parcel-id, parcel-uid, service-name, service-data-key}`. Service names tell you what each parcel holds: `EDIGatewayAPI`/`CommerceEDIfromService` = raw inbound X12, `FItoService` = translated app payload (e.g. NetSuite SalesOrder XML), `NetSuiteConnectorTo` = ERP write (service-data-key has the NS record id), `NetSuiteConnectorFrom` = raw ERP export for outbound docs, `InitialOutbound` = business-view source, `DRE`/`MapExtension`/`FI4` = internal mapping/validation stages.

## Transaction detail (GET)
| Path | Returns |
|---|---|
| `/transaction/{key}/payload/{parcel_id}` | `{"payload": "<text>"}` — content of one parcel: X12 for EDI stages, XML/JSON for app stages, the 997 for `ack-from-parcel-id`. `parcel_id` is `prod_<n>` from `parcels[]` or a bare parcel id (ack). |
| `/transaction/{key}/html?excludeAckView=true` | SPS "business view" HTML rendering of the document (meta `parcelId`) |

## Behaviour learned from live calls
- `/payload/{parcel}` returns 404 for most stages: SPS retains only the EDI that crossed the
  customer's connection (`CommerceEDIfromService` for docs we send, the last `CommerceEDIOut` for
  docs we receive), the 997 (`ack-from-parcel-id`), and ERP payloads for SPS-integrated ERPs.
- Older rows (mid-2026 and earlier) list parcels with only a bare `parcel-id` and no `id`; for those the payload endpoint takes the bare id (`prod_` prefix returns 404). Newer rows need the `prod_<n>` form from `id`.
- Bursts of payload requests get HTTP 429; back off ~1.5 s and retry.
- `metadata.status==Error`, `metadata.date-received=ge=…`/`=le=…`, `metadata.doc-type==…` all work in `_q`.
- `error-parcel-ids` payloads are not retrievable (404); the failing step is visible in `statuses[]`
  (`*_CompletedWithErrors`, `*_Errored`).

## Not captured yet
- Error text for `status=Error` transactions (user did not open an error row): probably `/payload/{error-parcel-id}` or an errors endpoint.
- Redelivery (`redeliveryJobs`), CSV export, advanced-search keyword mode, 3PL search (`use-3pl-transaction-search` flag).
